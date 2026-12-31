#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
=============================================================================
Xaloqi TestLab
FILE: xaloqi/runner.py  (CLI: testlab-run; legacy shim: tools/runner.py)

PURPOSE: Campaign runner — execute YAML-defined UDS test campaigns against
         a live or simulated ECU using the xaloqi-tester library.

         YAML schema is compatible with Xaloqi EDS jobrunner.py (IDEA-032).
         The same campaign YAML runs against both EDS jobrunner and TestLab
         runner — same vocabulary, same JSON output format.

         SOME/IP and SOVD actions, multi-ECU --workspace mode, and --rtos
         comparison are provided by xaloqi-tester-pro and discovered through
         the plugin seam (xaloqi.tester._plugins). Without pro installed
         they fail with a consistent "part of Xaloqi TestLab Pro" message.

USAGE:
    # List campaigns in a config
    testlab-run \
        --config core/examples/diagnostics_config.yaml \
        --list

    # Run a campaign against the Docker Compose ECU simulator (EDS config)
    testlab-run \
        --config core/examples/diagnostics_config.yaml \
        --campaign core/campaigns/basic_validation.yaml \
        --job eol_production_check \
        --interface vcan0 \
        --json reports/run_001.json

    # Dry-run: validate schema without connecting
    testlab-run \
        --config core/examples/diagnostics_config.yaml \
        --campaign core/campaigns/basic_validation.yaml \
        --dry-run

    # Run with standalone testlab_config.yaml (no EDS required)
    testlab-run \
        --config core/testlab_config.yaml \
        --campaign core/campaigns/standalone_validation.yaml \
        --job     basic_validation \
        --interface vcan0 \
        --json    reports/run.json

    # Run against VirtualBus (no hardware, for CI)
    testlab-run \
        --config core/examples/diagnostics_config.yaml \
        --campaign core/campaigns/basic_validation.yaml \
        --job eol_production_check \
        --virtual \
        --json reports/ci_run.json

    # RTOS comparison — run the same job on two CAN interfaces, diff the results
    testlab-run \
        --config   core/examples/diagnostics_config.yaml \
        --campaign core/campaigns/basic_validation.yaml \
        --job      eol_production_check \
        --rtos     zephyr,freertos \
        --rtos-interfaces vcan0,vcan1 \
        --rtos-out reports/rtos_diff.html

JSON OUTPUT CONTRACT (schema_version: 1):
    Identical to EDS jobrunner.py --json output. Consumable by testlab.py
    analyze / trend / report / compare commands.

DEPENDENCIES:
    xaloqi-tester (pip install xaloqi-tester)
    pyyaml >= 6.0

=============================================================================
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required. Run: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

# xaloqi-tester imports
try:
    from xaloqi.tester import (
        UdsTester, Session, ResetType, RoutineControl,
        NrcError, TimeoutError as UdsTimeoutError, TransportError, UdsError,
    )
    from xaloqi.tester import _plugins
    from xaloqi.tester._nrc import NRC_NAMES
    from xaloqi.tester._config import load_config
    from xaloqi.tester._security import derive_key
    from xaloqi.tester.transport.virtual import VirtualBus
except ImportError as _e:
    print(f"ERROR: xaloqi-tester not found: {_e}", file=sys.stderr)
    print("       Run: pip install xaloqi-tester", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------

RUNNER_VERSION      = "1.10.0"
JSON_SCHEMA_VERSION = 1


def check_library_version() -> None:
    """Abort if the imported xaloqi library is not the one this CLI ships with.

    `import xaloqi` resolves from site-packages (or whatever sys.path finds
    first). A stale install — e.g. `pip install -e .` left behind by a
    previous TestLab extraction directory — silently runs this CLI against an
    older library and an older ECU simulator: campaigns pass, but the code
    under test is not the code you extracted (TestLab#28, lessons/run-008).
    Fail loudly instead.
    """
    import xaloqi
    lib_version = getattr(xaloqi, "__version__", None)
    if lib_version == RUNNER_VERSION:
        return
    print(
        f"ERROR: xaloqi library version mismatch.\n"
        f"       runner.py is v{RUNNER_VERSION}, but 'import xaloqi' resolved\n"
        f"       v{lib_version or 'unknown (pre-1.4.1)'} from:\n"
        f"         {xaloqi.__file__}\n"
        f"       You are probably running against a stale install from a\n"
        f"       previous TestLab directory. Fix:\n"
        f"         pip uninstall xaloqi-tester\n"
        f"         pip install -e <this TestLab directory>",
        file=sys.stderr,
    )
    sys.exit(1)

# ---------------------------------------------------------------------------
# Colour output
# ---------------------------------------------------------------------------

RED    = "\033[31m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
CYAN   = "\033[36m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

USE_COLOUR = sys.stdout.isatty()


def col(c: str, s: str) -> str:
    return (c + s + RESET) if USE_COLOUR else s


RESET_TYPE_MAP = {
    "hard":     ResetType.HARD,
    "keyOffOn": ResetType.KEY_OFF,
    "soft":     ResetType.SOFT,
}

SESSION_MAP = {
    "default":     Session.DEFAULT,
    "extended":    Session.EXTENDED,
    "programming": Session.PROGRAMMING,
}

# "results" accepted as an alias for "requestResults": the per-routine YAML
# support: vocabulary elsewhere (["start", "stop", "results"]) uses the
# lowercase form, and the mismatch cost #12 a silent START/REQUEST_RESULT mixup.
ROUTINE_SUB_FN_MAP = {
    "start":          RoutineControl.START,
    "stop":           RoutineControl.STOP,
    "requestResults": RoutineControl.REQUEST_RESULT,
    "results":        RoutineControl.REQUEST_RESULT,
}

# The 29 built-in (free) actions. SOME/IP and SOVD actions are registered by
# xaloqi-tester-pro through the xaloqi_tester.runner_actions entry-point group.
VALID_ACTIONS = frozenset({
    "session", "security_access", "read_did", "write_did",
    "read_memory_by_address", "write_memory_by_address",
    "read_dtc", "clear_dtc", "read_dtc_fault_counter", "read_dtc_permanent",
    "read_dtc_snapshot", "read_dtc_stored_data", "read_dtc_extdata", "io_control",
    "routine", "request_download", "request_upload",
    "transfer_data", "request_transfer_exit", "ecu_reset",
    "tester_present", "delay", "assert", "foreach_did",
    "authenticate", "deauthenticate", "read_periodic",
    "inject_fault", "await_ecu",
})

# 0x2A transmissionMode names for the `read_periodic` action; a byte 1-3 works too.
PERIODIC_RATES = {"slow": 1, "medium": 2, "fast": 3}

# `await_ecu` defaults: how long to wait for the ECU, and the time from one
# TesterPresent request to the next (also how long each waits for its answer).
AWAIT_ECU_TIMEOUT_MS = 10000
AWAIT_ECU_POLL_MS = 100
# Over a transport with a connection (DoIP), await_ecu opens a new one when the
# old one is closed, or after this long without an answer: an ECU that lost its
# sockets in a restart does not close them. One TCP connect waits at most
# AWAIT_ECU_CONNECT_S, so a lost SYN does not cost its 1 s retransmission.
AWAIT_ECU_QUIET_S = 1.0
AWAIT_ECU_CONNECT_S = 0.5

# 0x2F inputOutputControlParameter names for the `io_control` action
# (ISO 14229-1:2026 clause 12.2). A byte value is accepted as well.
IO_CONTROL_PARAMS = {
    "return_control_to_ecu": 0x00,
    "reset_to_default":      0x01,
    "freeze_current_state":  0x02,
    "short_term_adjustment": 0x03,
}

# 0x29 `authenticate` modes. normal: one exchange. replay: a valid exchange,
# then the same proof again (the ECU must refuse it). stale_challenge: two
# 0x01 requests, the proof signed for the first challenge.
AUTH_MODES = ("normal", "replay", "stale_challenge")


def known_actions() -> frozenset:
    """Built-in actions plus any registered by installed plugins (pro)."""
    return VALID_ACTIONS | frozenset(_plugins.get_runner_actions())

# ---------------------------------------------------------------------------
# Data classes (identical schema to EDS jobrunner.py)
# ---------------------------------------------------------------------------

@dataclass
class StepResult:
    index:        int
    action:       str
    params:       Dict[str, Any]
    success:      bool
    skipped:      bool          = False  # executed=False, not a failure (e.g. SOVD no-op)
    duration_ms:  float         = 0.0
    request_pdu:  Optional[str] = None
    response_pdu: Optional[str] = None
    nrc:          Optional[int] = None
    nrc_name:     Optional[str] = None
    saved_var:    Optional[str] = None
    error:        Optional[str] = None
    ecu:          Optional[str] = None   # ECU name for workspace runs; None for single-ECU

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("saved_var", None)
        return d


def config_metadata(config: dict) -> dict:
    """Resolve ECU identity across both config formats testlab-run accepts.

    `UdsTester.from_config()` and `testlab-run` accept two shapes:

      EDS `diagnostics_config.yaml`     standalone `testlab_config.yaml`
      ---------------------------      -------------------------------
      metadata:                        ecu_name: MyECU
        ecu_name: BMS_MainController

    Everything downstream read `config["metadata"]["ecu_name"]` only, so for
    the standalone format -- the one `xaloqi-sim --demo` points new users at,
    and the one the README's CI recipe uses -- the campaign banner printed
    "ECU: ? v?" and the JSON/HTML reports carried an empty ECU name. The
    bundled example's own comment on that field reads "shown in campaign
    output and HTML reports", which it was not.

    Returns a metadata dict with the nested form taking precedence, falling
    back to the top-level keys.
    """
    meta = dict(config.get("metadata") or {})
    if not meta.get("ecu_name") and config.get("ecu_name"):
        meta["ecu_name"] = config["ecu_name"]
    if not meta.get("version") and config.get("ecu_version"):
        meta["version"] = config["ecu_version"]
    return meta


def format_ecu_identity(meta: dict) -> str:
    """Render "<name> v<version>" for the banner, omitting what is absent.

    The standalone config format has no version field, so printing "v?" for
    every standalone run is noise, not information.
    """
    name = meta.get("ecu_name") or "(unnamed ECU)"
    version = meta.get("version")
    return f"{name} v{version}" if version else str(name)


@dataclass
class JobResult:
    schema_version: int
    job_name:       str
    config_path:    str
    ecu_name:       str
    ecu_version:    str
    started_at:     str
    finished_at:    str
    duration_ms:    float
    success:        bool
    steps:          List[StepResult]
    variables:      Dict[str, str]
    summary:        str
    workspace_path: Optional[str] = None  # set when run via --workspace

    def to_dict(self) -> dict:
        d = asdict(self)
        d["steps"] = [s.to_dict() for s in self.steps]
        return d

# ---------------------------------------------------------------------------
# Schema validation (dry-run)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Allowed step keys (#4)
#
# The runner used to ignore any key it did not recognise, which for a test
# tool is a false-pass: misspelling `expect_nrc` as `expect_ncr` silently
# removed the assertion and the step still reported OK. Campaigns could be
# green while asserting nothing.
#
# Keys accepted on EVERY step, handled in the dispatch loop rather than in a
# per-action handler.
# ---------------------------------------------------------------------------

COMMON_STEP_KEYS = frozenset({
    "action",       # which action to run
    "ecu",          # workspace ECU selector
    "expect_nrc",   # step passes iff the ECU returns exactly this NRC
    "description",  # free-text, for humans reading the campaign
})

# Per-action keys, mirroring exactly what each _step_* handler reads.
# Keep in sync when an action gains a parameter -- the test
# tests/test_step_key_validation.py::test_table_matches_handlers asserts this.
ACTION_STEP_KEYS: Dict[str, frozenset] = {
    "session":                 frozenset({"value"}),
    "security_access":         frozenset({"level"}),
    "read_did":                frozenset({"did", "expect_ok", "save_as"}),
    "write_did":               frozenset({"did", "data"}),
    "read_memory_by_address":  frozenset({"address", "address_len", "size", "size_len", "save_as"}),
    "write_memory_by_address": frozenset({"address", "address_len", "size_len", "data"}),
    "read_dtc":                frozenset({"save_as", "dtc_count"}),
    "clear_dtc":               frozenset({"group"}),
    "read_dtc_fault_counter":  frozenset({"save_as"}),
    "read_dtc_permanent":      frozenset({"save_as", "dtc_count"}),
    "read_dtc_snapshot":       frozenset({"dtc", "record", "save_as", "record_count"}),
    "read_dtc_stored_data":    frozenset({"record", "save_as", "record_count"}),
    "read_dtc_extdata":        frozenset({"dtc", "record", "supported", "save_as", "record_count"}),
    "io_control":              frozenset({"did", "param", "data", "save_as"}),
    "routine":                 frozenset({"id", "sub_fn", "save_as"}),
    "request_download":        frozenset({"memory_address", "memory_size"}),
    "request_upload":          frozenset({"memory_address", "memory_size"}),
    "transfer_data":           frozenset({"file", "memory_address"}),
    "request_transfer_exit":   frozenset(),
    "ecu_reset":               frozenset({"reset_type", "wait_ms"}),
    "tester_present":          frozenset({"suppress"}),
    "delay":                   frozenset({"ms"}),
    "assert":                  frozenset({"variable", "length", "contains", "not_nrc"}),
    "foreach_did":             frozenset({"min_session", "expect_ok", "save_results"}),
    "authenticate":            frozenset({"cert", "key", "role", "client_challenge", "mode"}),
    "deauthenticate":          frozenset(),
    "read_periodic":           frozenset({
        "rate", "dids", "window_ms", "periodic_can_id", "save_as",
        "min_count", "max_count", "interval_ms", "tolerance_pct",
        "payload_length", "payload_min", "payload_max", "payload_signed"}),
    "inject_fault":            frozenset({"routine", "class"}),
    "await_ecu":               frozenset({"timeout_ms", "poll_ms", "save_as"}),
}


def allowed_step_keys(action: str) -> Optional[frozenset]:
    """Keys this action accepts, or None if the action is unknown here.

    Returns None for plugin (pro) actions so their steps are not rejected by
    a table that cannot know their parameters.
    """
    if action not in ACTION_STEP_KEYS:
        return None
    return COMMON_STEP_KEYS | ACTION_STEP_KEYS[action]


def _suggest_key(unknown: str, allowed: frozenset) -> str:
    """'did you mean' for a near-miss, which is the common case (#4)."""
    import difflib
    close = difflib.get_close_matches(unknown, sorted(allowed), n=1, cutoff=0.7)
    return f" Did you mean '{close[0]}'?" if close else ""


def validate_job_schema(
    job_name: str,
    job_def: dict,
    known_ecus: Optional[set] = None,
) -> List[str]:
    errors = []
    if not isinstance(job_def, dict):
        return [f"{job_name}: must be a mapping"]

    steps = job_def.get("steps", [])
    if not isinstance(steps, list) or len(steps) == 0:
        errors.append(f"{job_name}: 'steps' must be a non-empty list")
        return errors

    on_failure = job_def.get("on_failure", "abort")
    if on_failure not in ("abort", "continue"):
        errors.append(
            f"{job_name}: on_failure must be 'abort' or 'continue', got '{on_failure}'"
        )

    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"{job_name}.steps[{i}]: must be a mapping")
            continue
        action = step.get("action")
        valid = known_actions()
        if not action:
            errors.append(f"{job_name}.steps[{i}]: missing 'action' field")
        elif action not in valid:
            if action in _plugins.PRO_ACTIONS:
                errors.append(
                    f"{job_name}.steps[{i}]: "
                    + _plugins.pro_missing_message("runner_actions", action)
                )
            else:
                errors.append(
                    f"{job_name}.steps[{i}]: unknown action '{action}'. "
                    f"Valid: {sorted(valid)}"
                )
        else:
            if action == "session":
                v = step.get("value")
                if v not in SESSION_MAP:
                    errors.append(
                        f"{job_name}.steps[{i}] (session): value must be one of "
                        f"{list(SESSION_MAP.keys())}, got '{v}'"
                    )
            elif action == "security_access":
                lvl = step.get("level")
                if not isinstance(lvl, int) or lvl < 1:
                    errors.append(
                        f"{job_name}.steps[{i}] (security_access): "
                        f"'level' must be a positive integer"
                    )
            elif action in ("read_did", "write_did"):
                did = step.get("did")
                if not did or not re.match(r"^0x[0-9A-Fa-f]{4}$", str(did)):
                    errors.append(
                        f"{job_name}.steps[{i}] ({action}): "
                        f"'did' must be a 4-digit hex string (e.g. 0xF190)"
                    )
            elif action == "authenticate":
                for f in ("cert", "key"):
                    if not isinstance(step.get(f), str) or not step.get(f):
                        errors.append(
                            f"{job_name}.steps[{i}] (authenticate): '{f}' must be a file path")
                mode = step.get("mode", "normal")
                if mode not in AUTH_MODES:
                    errors.append(
                        f"{job_name}.steps[{i}] (authenticate): 'mode' must be one of "
                        f"{list(AUTH_MODES)}, got '{mode}'")
                role = step.get("role")
                if role is not None and (not isinstance(role, str) or not role):
                    errors.append(
                        f"{job_name}.steps[{i}] (authenticate): 'role' must be a non-empty string")
                chc = step.get("client_challenge")
                if chc is not None and not re.match(r"^([0-9A-Fa-f]{2})+$", str(chc)):
                    errors.append(
                        f"{job_name}.steps[{i}] (authenticate): 'client_challenge' must be "
                        f"hex bytes (e.g. 0102030405060708)")
            elif action == "routine":
                sub_fn = step.get("sub_fn", "start")
                if sub_fn not in ROUTINE_SUB_FN_MAP:
                    errors.append(
                        f"{job_name}.steps[{i}] (routine): 'sub_fn' must be one of "
                        f"{sorted(ROUTINE_SUB_FN_MAP)}, got '{sub_fn}'"
                    )
            elif action == "ecu_reset":
                reset_type = step.get("reset_type", "soft")
                if not (isinstance(reset_type, str) and reset_type in RESET_TYPE_MAP):
                    errors.append(
                        f"{job_name}.steps[{i}] (ecu_reset): 'reset_type' must be one of "
                        f"{sorted(RESET_TYPE_MAP)}, got {reset_type!r}")
            elif action == "io_control":
                if "did" not in step:
                    errors.append(f"{job_name}.steps[{i}] (io_control): 'did' is required")
                p = step.get("param", "short_term_adjustment")
                if not (isinstance(p, str) and p in IO_CONTROL_PARAMS):
                    try:
                        _parse_byte(p)
                    except (TypeError, ValueError):
                        errors.append(
                            f"{job_name}.steps[{i}] (io_control): 'param' must be one of "
                            f"{sorted(IO_CONTROL_PARAMS)} or a byte, got {p!r}")
            elif action == "read_periodic":
                errors.extend(_read_periodic_schema_errors(f"{job_name}.steps[{i}]", step))
            elif action == "inject_fault":
                errors.extend(_inject_fault_schema_errors(f"{job_name}.steps[{i}]", step))
            elif action == "await_ecu":
                errors.extend(_await_ecu_schema_errors(f"{job_name}.steps[{i}]", step))
            elif action == "read_dtc_stored_data":
                if "record" in step:
                    try:
                        _parse_byte(step["record"])
                    except (TypeError, ValueError):
                        errors.append(
                            f"{job_name}.steps[{i}] (read_dtc_stored_data): 'record' must be "
                            f"a byte (0x01-0xFE, or 0xFF for all), got {step['record']!r}")
            elif action == "read_dtc_extdata":
                if "dtc" not in step and "record" not in step:
                    errors.append(
                        f"{job_name}.steps[{i}] (read_dtc_extdata): give 'dtc' (0x06) or "
                        "'record' (0x16, or 0x1A with supported: true)")
                if "dtc" in step and step.get("supported"):
                    errors.append(
                        f"{job_name}.steps[{i}] (read_dtc_extdata): 'supported' (0x1A) "
                        "takes 'record', not 'dtc'")
        # Unknown / misspelled step keys (#4). A key the runner does not
        # consume used to be silently discarded, so a typo'd assertion
        # removed the assertion and the step still passed.
        if action:
            allowed = allowed_step_keys(action)
            if allowed is not None:
                for key in sorted(set(step) - allowed):
                    errors.append(
                        f"{job_name}.steps[{i}] ({action}): unknown key "
                        f"'{key}'.{_suggest_key(key, allowed)} "
                        f"Valid keys: {sorted(allowed)}"
                    )

        # Workspace ecu: field validation
        ecu_name = step.get("ecu")
        if ecu_name is not None and known_ecus is not None:
            if ecu_name not in known_ecus:
                errors.append(
                    f"{job_name}.steps[{i}]: 'ecu: {ecu_name}' not found in workspace. "
                    f"Known ECUs: {sorted(known_ecus)}"
                )
    return errors


_DOWNLOAD_STEPS = ("request_download", "transfer_data", "request_transfer_exit")


def job_warnings(job_name: str, job_def: dict) -> List[str]:
    """Campaign steps that are valid but that an EDS ECU will refuse.

    `transfer_data` runs the whole download itself (0x34, every 0x36 block,
    0x37). A `request_download` right before it (no 0x37 between) makes its
    own 0x34 the second one (NRC 0x22); a `request_transfer_exit` right after
    it is a 0x37 with no download running (NRC 0x24). Steps with expect_nrc
    test a refusal on purpose and are left alone (TestLab#102).
    """
    steps = job_def.get("steps") if isinstance(job_def, dict) else None
    if not isinstance(steps, list):
        return []
    warnings = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("action") != "transfer_data":
            continue
        ecu = step.get("ecu")
        same = [(j, s) for j, s in enumerate(steps) if isinstance(s, dict)
                and s.get("action") in _DOWNLOAD_STEPS and s.get("ecu") == ecu]
        before = [(j, s) for j, s in same if j < i]
        after = [(j, s) for j, s in same if j > i]
        if before and before[-1][1]["action"] == "request_download" \
                and "expect_nrc" not in before[-1][1]:
            warnings.append(
                f"{job_name}.steps[{before[-1][0]}] (request_download) before "
                f"steps[{i}] (transfer_data): transfer_data sends its own 0x34, so the "
                "ECU refuses it with NRC 0x22 (a download is already running). "
                "Drop the request_download step.")
        if after and after[0][1]["action"] == "request_transfer_exit" \
                and "expect_nrc" not in after[0][1]:
            warnings.append(
                f"{job_name}.steps[{after[0][0]}] (request_transfer_exit) after "
                f"steps[{i}] (transfer_data): transfer_data already ends the download "
                "with 0x37, so the ECU refuses this one with NRC 0x24. "
                "Drop the request_transfer_exit step.")
    return warnings


def _print_job_warnings(names, jobs) -> None:
    for name in names:
        for w in job_warnings(name, jobs.get(name, {})):
            print(col(YELLOW, "WARN") + f"  {w}")


def dry_run_config(
    config: dict,
    job_filter: Optional[str] = None,
    workspace_config=None,
) -> int:
    """
    Validate job schema without connecting to any ECU.

    Args:
        config:           Merged config dict (diagnostics + campaign).
        job_filter:       If set, only validate this job name.
        workspace_config: WorkspaceConfig instance; when provided, step 'ecu:'
                          fields are validated against the workspace ECU names.
    """
    jobs = config.get("jobs", {})
    if not jobs:
        print(col(YELLOW, "WARNING: no 'jobs:' block found in config"))
        return 0

    targets = {job_filter: jobs[job_filter]} if job_filter and job_filter in jobs else jobs
    all_errors: List[str] = []

    known_ecus = (
        {e.name for e in workspace_config.ecus} if workspace_config is not None else None
    )
    for name, defn in targets.items():
        all_errors.extend(validate_job_schema(name, defn, known_ecus=known_ecus))
    _print_job_warnings(list(targets), targets)

    if all_errors:
        print(col(RED, "FAIL") + "  Schema validation errors:")
        for err in all_errors:
            print(f"       {err}")
        return 1

    for name in targets:
        step_count = len(targets[name].get("steps", []))
        print(f"  {col(GREEN, 'OK')}   {name} ({step_count} steps)")
    return 0

# ---------------------------------------------------------------------------
# Variable interpolation
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def interpolate(value: Any, variables: Dict[str, bytes]) -> Any:
    if not isinstance(value, str):
        return value
    m = _VAR_RE.fullmatch(value)
    if m:
        name = m.group(1)
        if name not in variables:
            raise ValueError(f"Undefined variable '${{{name}}}'")
        return variables[name]

    def _sub(match):
        name = match.group(1)
        if name not in variables:
            raise ValueError(f"Undefined variable '${{{name}}}'")
        return variables[name].hex()

    return _VAR_RE.sub(_sub, value)

# ---------------------------------------------------------------------------
# PDU helpers
# ---------------------------------------------------------------------------

def _hex(data: Optional[bytes]) -> Optional[str]:
    return data.hex().upper() if data else None


def _parse_hex(s: str) -> bytes:
    s = s.strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    return bytes.fromhex(s.replace(" ", ""))


def _parse_byte(value: Any) -> int:
    """A record number or parameter byte: int, or "0x01" / "1" as text."""
    v = value if isinstance(value, int) and not isinstance(value, bool) else int(str(value), 0)
    if not 0 <= v <= 0xFF:
        raise ValueError(f"not a byte: {value!r}")
    return v


def _did_int(did_str: str) -> int:
    return int(did_str, 16)


def _periodic_rate(value: Any) -> int:
    """0x2A transmissionMode from a campaign value: slow / medium / fast or 1-3."""
    if isinstance(value, str) and value.lower() in PERIODIC_RATES:
        return PERIODIC_RATES[value.lower()]
    if isinstance(value, int) and not isinstance(value, bool) and value in (1, 2, 3):
        return value
    raise ValueError(f"'rate' must be slow, medium, fast or 1-3, got {value!r}")


def _periodic_dids(value: Any) -> List[int]:
    """Periodic DIDs from a campaign list: 0xF2xx, or the low byte alone."""
    if not isinstance(value, list) or not value:
        raise ValueError("'dids' must be a non-empty list of periodic DIDs (e.g. [0xF200])")
    out = []
    for d in value:
        try:
            n = d if isinstance(d, int) and not isinstance(d, bool) else int(str(d), 0)
        except ValueError:
            raise ValueError(f"'dids': {d!r} is not a number") from None
        if not (0xF200 <= n <= 0xF2FF or 0 <= n <= 0xFF):
            raise ValueError(f"'dids': {d!r} is not a periodic DID (0xF200-0xF2FF or 0x00-0xFF)")
        out.append(n & 0xFF)
    return out


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _read_periodic_schema_errors(where: str, step: dict) -> List[str]:
    errors = []
    try:
        _periodic_rate(step.get("rate"))
    except ValueError as e:
        errors.append(f"{where} (read_periodic): {e}")
    try:
        _periodic_dids(step.get("dids"))
    except ValueError as e:
        errors.append(f"{where} (read_periodic): {e}")
    w = step.get("window_ms", 1000)
    if not _is_num(w) or w <= 0:
        errors.append(f"{where} (read_periodic): 'window_ms' must be a number > 0")
    for key in ("min_count", "max_count", "payload_length"):
        if key in step and (not isinstance(step[key], int) or isinstance(step[key], bool) or step[key] < 0):
            errors.append(f"{where} (read_periodic): '{key}' must be an integer >= 0")
    for key in ("interval_ms", "tolerance_pct"):
        if key in step and (not _is_num(step[key]) or step[key] <= 0):
            errors.append(f"{where} (read_periodic): '{key}' must be a number > 0")
    for key in ("payload_min", "payload_max"):
        if key in step and (not isinstance(step[key], int) or isinstance(step[key], bool)):
            errors.append(f"{where} (read_periodic): '{key}' must be an integer")
    if "tolerance_pct" in step and "interval_ms" not in step:
        errors.append(f"{where} (read_periodic): 'tolerance_pct' needs 'interval_ms'")
    if "periodic_can_id" in step:
        try:
            int(str(step["periodic_can_id"]), 0)
        except ValueError:
            errors.append(f"{where} (read_periodic): 'periodic_can_id' must be a CAN ID (e.g. 0x5E8)")
    if "save_as" in step and (not isinstance(step["save_as"], str) or not step["save_as"]):
        errors.append(f"{where} (read_periodic): 'save_as' must be a variable name")
    return errors


def _routine_id(value: Any) -> int:
    """A routine identifier: "0xFDF0", or the number (unquoted 0xFDF0 in YAML)."""
    v = value if isinstance(value, int) and not isinstance(value, bool) else int(str(value), 16)
    if not 0 <= v <= 0xFFFF:
        raise ValueError(f"not a 2-byte routine identifier: {value!r}")
    return v


def _inject_fault_schema_errors(where: str, step: dict) -> List[str]:
    errors = []
    for key, parse, what in (("routine", _routine_id, "a 2-byte routine identifier (e.g. 0xFDF0)"),
                             ("class", _parse_byte, "a byte (e.g. 0x04)")):
        try:
            parse(step.get(key))
        except (TypeError, ValueError):
            errors.append(f"{where} (inject_fault): '{key}' must be {what}, got {step.get(key)!r}")
    return errors


def _await_ecu_schema_errors(where: str, step: dict) -> List[str]:
    errors = []
    for key in ("timeout_ms", "poll_ms"):
        if key in step and (not _is_num(step[key]) or step[key] <= 0):
            errors.append(f"{where} (await_ecu): '{key}' must be a number > 0")
    if "save_as" in step and (not isinstance(step["save_as"], str) or not step["save_as"]):
        errors.append(f"{where} (await_ecu): 'save_as' must be a variable name")
    return errors


def _parse_nrc(raw) -> int:
    """Parse an expect_nrc value from YAML — accepts int (0x7F → 127) or hex string '0x7F'."""
    if isinstance(raw, int):
        return raw
    return int(str(raw), 16)

# ---------------------------------------------------------------------------
# Campaign executor
# ---------------------------------------------------------------------------

class CampaignExecutor:
    """
    Executes a single named job from a campaign YAML file.
    All UDS operations go through UdsTester from xaloqi-tester.

    Supports multi-ECU workspaces: when `testers` is provided, campaign steps
    may specify 'ecu: <name>' to target a specific ECU. Steps without 'ecu:'
    target the default tester.
    """

    def __init__(
        self,
        config: dict,
        config_path: str,
        tester: UdsTester,
        verbose: bool = False,
        testers: Optional[Dict[str, UdsTester]] = None,
        someip_virtual: bool = False,
        someip_host_override: Optional[str] = None,
    ) -> None:
        self.config      = config
        self.config_path = config_path
        self.tester      = tester
        self.verbose     = verbose
        self.variables: Dict[str, bytes] = {}
        # ECU name (None: the default ECU) -> when inject_fault sent its request
        self._fault_sent: Dict[Optional[str], float] = {}
        # Multi-ECU workspace support: name -> UdsTester
        self._testers: Dict[str, UdsTester] = testers or {}
        self._workspace_path: Optional[str] = None  # set by the workspace hook
        self._workspace_config = None               # set by the workspace hook
        self._someip_virtual = someip_virtual
        self._someip_host_override = someip_host_override
        # SOVD base URL from config section (step or workspace EcuDef may override).
        # Also drives the free skip semantics in _is_sovd_transport.
        self._sovd_base_url: str = config.get("sovd", {}).get("base_url", "")
        # Plugin scratch space. Pro action handlers keep per-job resources here
        # (e.g. SOME/IP bus pools) and append an async close callback to
        # plugin_closers for each resource that must be closed at job end.
        self.plugin_state: Dict[str, Any] = {}
        self.plugin_closers: List[Any] = []

    def resolve_tester(self, step: dict) -> UdsTester:
        """Public alias of _resolve_tester for plugin action handlers."""
        return self._resolve_tester(step)

    def _resolve_tester(self, step: dict) -> UdsTester:
        """Return the UdsTester for this step, honouring the 'ecu:' field."""
        ecu_name = step.get("ecu")
        if ecu_name and self._testers:
            if ecu_name not in self._testers:
                raise ValueError(
                    f"Step references unknown ECU '{ecu_name}'. "
                    f"Available in workspace: {list(self._testers.keys())}"
                )
            return self._testers[ecu_name]
        if self.tester is None:
            # A SOVD-only workspace has no UDS ECU (TestLab#150)
            raise ValueError("this workspace has no UDS ECU (only SOVD entries), so a "
                             "UDS step cannot run; use a sovd_* action")
        return self.tester

    async def execute_job(self, job_name: str) -> JobResult:
        """Execute a named job and return JobResult regardless of outcome."""
        # Find job in campaign config, then fall back to diagnostics_config jobs
        jobs = self.config.get("jobs", {})
        if job_name not in jobs:
            available = list(jobs.keys())
            raise ValueError(
                f"Job '{job_name}' not found. Available: {available}"
            )

        job_def    = jobs[job_name]
        steps      = job_def.get("steps", [])
        on_fail    = job_def.get("on_failure", "abort")
        meta       = config_metadata(self.config)

        started_at   = datetime.now(timezone.utc).isoformat()
        step_results = []
        job_ok       = True
        self.variables = {}
        self._fault_sent = {}

        print()
        print(col(BOLD, "─" * 65))
        print(f"  Config:  {self.config_path}")
        print(f"  ECU:     {format_ecu_identity(meta)}")
        print(f"  Job:     {job_name}")
        desc = job_def.get("description", "")
        if desc:
            print(f"  Desc:    {desc.strip()}")
        print(col(BOLD, "─" * 65))
        print()

        t_job_start = time.monotonic()

        for i, step_def in enumerate(steps):
            label = self._step_label(step_def)
            ecu_tag = ""
            if self._testers and step_def.get("ecu"):
                ecu_tag = f"[{step_def['ecu']}] "
            print(f"  [{i+1:02d}/{len(steps):02d}] {ecu_tag}{label:<35}", end="", flush=True)

            t_start = time.monotonic()
            result  = await self._execute_step(step_def, i + 1)
            result.duration_ms = (time.monotonic() - t_start) * 1000

            step_results.append(result)
            self._print_outcome(result)

            if not result.success:
                job_ok = False
                if on_fail == "abort":
                    print()
                    print(f"  {col(RED, 'ABORTED')} at step {i+1} (on_failure: abort)")
                    break

        job_duration_ms = (time.monotonic() - t_job_start) * 1000
        finished_at     = datetime.now(timezone.utc).isoformat()

        # Close any plugin-held resources opened during this job
        # (SOME/IP buses, SOVD clients — registered by pro action handlers).
        # A close() failure doesn't change the job's already-computed result,
        # but silently swallowing it left zero diagnostic trail for a real
        # leaked resource (e.g. a SocketCAN handle that won't release) —
        # print a warning naming the resource instead (2026-09-27 campaign).
        for closer in self.plugin_closers:
            try:
                await closer()
            except Exception as exc:
                owner = getattr(closer, "__self__", None)
                label = type(owner).__name__ if owner is not None else repr(closer)
                print(col(YELLOW, f"WARNING: failed to close {label}: {exc}"))
        self.plugin_closers.clear()
        self.plugin_state.clear()

        passed_count  = sum(1 for s in step_results if s.success and not s.skipped)
        skipped_count = sum(1 for s in step_results if s.skipped)
        summary       = f"{passed_count}/{len(step_results)} steps passed"
        if skipped_count:
            summary += f", {skipped_count} skipped (not executed)"

        print()
        print(col(BOLD, "─" * 65))
        outcome = col(GREEN, "PASS") if job_ok else col(RED, "FAIL")
        print(f"  Result:  {outcome}")
        print(f"  Steps:   {summary}")
        print(f"  Time:    {job_duration_ms:.0f} ms")
        print(col(BOLD, "─" * 65))
        print()

        return JobResult(
            schema_version = JSON_SCHEMA_VERSION,
            job_name       = job_name,
            config_path    = self.config_path,
            ecu_name       = meta.get("ecu_name", ""),
            ecu_version    = meta.get("version", ""),
            started_at     = started_at,
            finished_at    = finished_at,
            duration_ms    = round(job_duration_ms, 2),
            success        = job_ok,
            steps          = step_results,
            variables      = {k: v.hex() for k, v in self.variables.items()},
            summary        = summary,
            workspace_path = self._workspace_path,
        )

    async def _execute_step(self, step: dict, index: int) -> StepResult:
        action = step.get("action", "")
        params = {k: v for k, v in step.items() if k != "action"}

        dispatch = {
            "session":               self._step_session,
            "security_access":       self._step_security_access,
            "read_did":                  self._step_read_did,
            "write_did":                 self._step_write_did,
            "read_memory_by_address":    self._step_read_memory_by_address,
            "write_memory_by_address":   self._step_write_memory_by_address,
            "read_dtc":                  self._step_read_dtc,
            "clear_dtc":             self._step_clear_dtc,
            "read_dtc_fault_counter": self._step_read_dtc_fault_counter,
            "read_dtc_permanent":    self._step_read_dtc_permanent,
            "read_dtc_snapshot":     self._step_read_dtc_snapshot,
            "read_dtc_stored_data":  self._step_read_dtc_stored_data,
            "read_dtc_extdata":      self._step_read_dtc_extdata,
            "io_control":            self._step_io_control,
            "routine":               self._step_routine,
            "request_download":      self._step_request_download,
            "request_upload":        self._step_request_upload,
            "transfer_data":         self._step_transfer_data,
            "request_transfer_exit": self._step_transfer_exit,
            "ecu_reset":             self._step_ecu_reset,
            "tester_present":        self._step_tester_present,
            "delay":                 self._step_delay,
            "assert":                self._step_assert,
            "foreach_did":           self._step_foreach_did,
            "authenticate":          self._step_authenticate,
            "deauthenticate":        self._step_deauthenticate,
            "read_periodic":         self._step_read_periodic,
            "inject_fault":          self._step_inject_fault,
            "await_ecu":             self._step_await_ecu,
        }

        handler = dispatch.get(action)
        plugin_handler = None
        if handler is None:
            # SOME/IP, SOVD and future plugin actions:
            # async handler(executor, step, index) -> StepResult
            plugin_handler = _plugins.get_runner_actions().get(action)
        if handler is None and plugin_handler is None:
            if action in _plugins.PRO_ACTIONS:
                error = _plugins.pro_missing_message("runner_actions", action)
            else:
                error = f"Unknown action: '{action}'"
            return StepResult(
                index=index, action=action, params=params,
                success=False, error=error,
            )
        ecu_name_for_step: Optional[str] = step.get("ecu") if self._testers else None

        try:
            if plugin_handler is not None:
                result = await plugin_handler(self, step, index)
            else:
                result = await handler(step, index)
            if ecu_name_for_step is not None:
                result.ecu = ecu_name_for_step

            # expect_nrc: step passes iff the ECU returned exactly this NRC code.
            # Takes precedence over expect_ok when both are present.
            expect_nrc_raw = step.get("expect_nrc")
            if expect_nrc_raw is not None:
                expected_nrc = _parse_nrc(expect_nrc_raw)
                if result.nrc is not None:
                    matched = result.nrc == expected_nrc
                    result.success = matched
                    result.error = (
                        None if matched
                        else f"Expected NRC 0x{expected_nrc:02X}, got NRC 0x{result.nrc:02X} ({result.nrc_name or ''})"
                    )
                elif result.success:
                    result.success = False
                    result.error = f"Expected NRC 0x{expected_nrc:02X} but step produced a positive response"
                else:
                    result.success = False
                    if not result.error:
                        result.error = f"Expected NRC 0x{expected_nrc:02X} but step produced no response"

            return result
        except Exception as exc:
            return StepResult(
                index=index, action=action, params=params,
                success=False, error=f"{type(exc).__name__}: {exc}",
                ecu=ecu_name_for_step,
            )

    # ── Step handlers ────────────────────────────────────────────────────────

    def _is_sovd_transport(self) -> bool:
        """True when the config declares this ECU uses SOVD transport."""
        return (
            bool(self._sovd_base_url)
            or self.config.get("ecu", {}).get("transport") == "sovd"
        )

    async def _step_session(self, step: dict, index: int) -> StepResult:
        value   = step.get("value", "default")
        if self._is_sovd_transport():
            # Session negotiation is not applicable over SOVD REST.
            # skipped=True: the step was NOT executed — reporting it as a
            # plain pass would let a campaign "validate" session control
            # vacuously (validation report Bug 9).
            return StepResult(
                index=index, action="session",
                params={"value": value}, success=True, skipped=True,
                error="[SOVD] session step is not applicable over SOVD transport — skipped",
            )
        session = SESSION_MAP.get(value)
        if session is None:
            return StepResult(
                index=index, action="session",
                params={"value": value}, success=False,
                error=f"Unknown session value '{value}'",
            )
        try:
            resp = await self._resolve_tester(step).session(session)
            return StepResult(
                index=index, action="session",
                params={"value": value}, success=True,
                response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="session",
                params={"value": value}, success=False,
                nrc=e.nrc, nrc_name=e.name,
                error=str(e),
            )

    async def _step_security_access(self, step: dict, index: int) -> StepResult:
        level = step.get("level", 1)
        if self._is_sovd_transport():
            # SecurityAccess challenges are not applicable over SOVD REST.
            # skipped=True: the step was NOT executed — a campaign
            # "validating" security unlock over SOVD must not pass vacuously
            # (validation report Bug 9).
            return StepResult(
                index=index, action="security_access",
                params={"level": level}, success=True, skipped=True,
                error="[SOVD] security_access step is not applicable over SOVD transport — skipped",
            )
        try:
            resp = await self._resolve_tester(step).security_access(level=level)
            return StepResult(
                index=index, action="security_access",
                params={"level": level}, success=True,
                response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="security_access",
                params={"level": level}, success=False,
                nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    def _auth_path(self, path: str) -> str:
        """A cert/key path as written, else relative to the config file."""
        if os.path.exists(path) or os.path.isabs(path):
            return path
        alt = os.path.join(os.path.dirname(os.path.abspath(self.config_path)), path)
        return alt if os.path.exists(alt) else path

    async def _step_authenticate(self, step: dict, index: int) -> StepResult:
        """0x29 APCE unidirectional: 0x01 (certificate) then 0x03 (proof)."""
        from .tester._auth import (
            certificate_has_role, load_certificate, load_private_key, sign_challenge)
        cert_path = self._auth_path(str(step.get("cert", "")))
        key_path  = self._auth_path(str(step.get("key", "")))
        role      = step.get("role")
        mode      = step.get("mode", "normal")
        chc       = bytes.fromhex(str(step.get("client_challenge", "")))
        params    = {"cert": step.get("cert"), "role": role, "mode": mode}
        if self._is_sovd_transport():
            return StepResult(
                index=index, action="authenticate", params=params, success=True, skipped=True,
                error="[SOVD] authenticate step is not applicable over SOVD transport — skipped",
            )
        try:
            cert = load_certificate(cert_path)
            key  = load_private_key(key_path)
        except (OSError, ValueError) as e:
            return StepResult(index=index, action="authenticate", params=params,
                              success=False, error=f"authenticate: {e}")
        if role is not None and not certificate_has_role(cert, role):
            return StepResult(
                index=index, action="authenticate", params=params, success=False,
                error=f"authenticate: certificate '{step.get('cert')}' does not carry role '{role}'")
        tester = self._resolve_tester(step)
        try:
            if mode == "stale_challenge":
                old = await tester.verify_certificate_unidirectional(cert, chc)
                await tester.verify_certificate_unidirectional(cert, chc)
                resp = await tester.proof_of_ownership(sign_challenge(key, old.challenge, chc))
            else:
                ch = await tester.verify_certificate_unidirectional(cert, chc)
                proof = sign_challenge(key, ch.challenge, chc)
                resp = await tester.proof_of_ownership(proof)
                if mode == "replay":
                    resp = await tester.proof_of_ownership(proof)
            return StepResult(index=index, action="authenticate", params=params,
                              success=True, response_pdu=_hex(resp.raw))
        except NrcError as e:
            return StepResult(index=index, action="authenticate", params=params,
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_deauthenticate(self, step: dict, index: int) -> StepResult:
        """0x29 0x00 deAuthenticate."""
        if self._is_sovd_transport():
            return StepResult(
                index=index, action="deauthenticate", params={}, success=True, skipped=True,
                error="[SOVD] deauthenticate step is not applicable over SOVD transport — skipped",
            )
        try:
            resp = await self._resolve_tester(step).deauthenticate()
            return StepResult(index=index, action="deauthenticate", params={},
                              success=True, request_pdu="29 00", response_pdu=_hex(resp.raw))
        except NrcError as e:
            return StepResult(index=index, action="deauthenticate", params={},
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_read_did(self, step: dict, index: int) -> StepResult:
        did_str   = step.get("did", "")
        expect_ok = step.get("expect_ok", True)
        save_as   = step.get("save_as")
        did_id    = _did_int(did_str)

        pdu_bytes = bytes([0x22, (did_id >> 8) & 0xFF, did_id & 0xFF])

        try:
            resp = await self._resolve_tester(step).read_did(did_id)
            if save_as and expect_ok:
                self.variables[save_as] = resp.data
            return StepResult(
                index=index, action="read_did",
                params={"did": did_str, "expect_ok": expect_ok},
                success=expect_ok,
                request_pdu=_hex(pdu_bytes),
                response_pdu=_hex(resp.raw),
                saved_var=save_as if expect_ok else None,
                error=(
                    None if expect_ok
                    else f"Expected DID 0x{did_id:04X} read to fail (expect_ok: false)"
                         f" but ECU returned a positive response"
                ),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="read_did",
                params={"did": did_str, "expect_ok": expect_ok},
                success=not expect_ok,
                request_pdu=_hex(pdu_bytes),
                nrc=e.nrc, nrc_name=e.name,
                error=None if not expect_ok else str(e),
            )

    async def _step_write_did(self, step: dict, index: int) -> StepResult:
        did_str = step.get("did", "")
        data    = step.get("data", "")
        did_id  = _did_int(did_str)

        resolved = interpolate(data, self.variables)
        data_bytes = resolved if isinstance(resolved, bytes) else _parse_hex(str(resolved))

        pdu_bytes = bytes([0x2E, (did_id >> 8) & 0xFF, did_id & 0xFF]) + data_bytes

        try:
            resp = await self._resolve_tester(step).write_did(did_id, data_bytes)
            return StepResult(
                index=index, action="write_did",
                params={"did": did_str, "data_length": len(data_bytes)},
                success=True,
                request_pdu=_hex(pdu_bytes),
                response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="write_did",
                params={"did": did_str, "data_length": len(data_bytes)},
                success=False,
                request_pdu=_hex(pdu_bytes),
                nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_read_memory_by_address(self, step: dict, index: int) -> StepResult:
        addr_raw    = step.get("address", "0x00000000")
        size_raw    = step.get("size", 0)
        address_len = int(step.get("address_len", 4))
        size_len    = int(step.get("size_len", 4))
        save_as     = step.get("save_as")
        address     = int(str(addr_raw), 0) if isinstance(addr_raw, str) else int(addr_raw)
        size        = int(size_raw)

        try:
            resp = await self._resolve_tester(step).read_memory_by_address(
                address, size, address_len, size_len,
            )
            if save_as:
                self.variables[save_as] = resp.data
            return StepResult(
                index=index, action="read_memory_by_address",
                params={"address": hex(address), "size": size},
                success=True, response_pdu=_hex(resp.raw),
                saved_var=save_as,
            )
        except NrcError as e:
            return StepResult(
                index=index, action="read_memory_by_address",
                params={"address": hex(address), "size": size},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_write_memory_by_address(self, step: dict, index: int) -> StepResult:
        addr_raw    = step.get("address", "0x00000000")
        data_raw    = step.get("data", "")
        address_len = int(step.get("address_len", 4))
        size_len    = int(step.get("size_len", 4))
        address     = int(str(addr_raw), 0) if isinstance(addr_raw, str) else int(addr_raw)

        resolved   = interpolate(data_raw, self.variables)
        data_bytes = resolved if isinstance(resolved, bytes) else _parse_hex(str(resolved))

        try:
            resp = await self._resolve_tester(step).write_memory_by_address(
                address, data_bytes, address_len, size_len,
            )
            return StepResult(
                index=index, action="write_memory_by_address",
                params={"address": hex(address), "size": len(data_bytes)},
                success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="write_memory_by_address",
                params={"address": hex(address), "size": len(data_bytes)},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_read_dtc(self, step: dict, index: int) -> StepResult:
        save_as = step.get("save_as")
        expect_count = step.get("dtc_count")
        try:
            resp = await self._resolve_tester(step).read_dtcs()
            if save_as:
                self.variables[save_as] = resp.raw
            # dtc_count is an assertion, not just a reported figure (#4): it
            # used to be written into params and never compared, so
            # `dtc_count: 999` passed against an ECU reporting none.
            count = len(resp.dtcs)
            mismatch = expect_count is not None and count != expect_count
            return StepResult(
                index=index, action="read_dtc",
                params={"dtc_count": count},
                success=not mismatch,
                response_pdu=_hex(resp.raw),
                saved_var=save_as,
                error=(
                    f"Expected {expect_count} DTC(s), ECU reported {count}"
                    if mismatch else None
                ),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="read_dtc", params={},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_clear_dtc(self, step: dict, index: int) -> StepResult:
        group_str = step.get("group", "0xFFFFFF")
        group     = int(group_str, 16) if isinstance(group_str, str) else group_str
        try:
            resp = await self._resolve_tester(step).clear_dtcs(group=group)
            return StepResult(
                index=index, action="clear_dtc",
                params={"group": group_str}, success=True,
                response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="clear_dtc",
                params={"group": group_str}, success=False,
                nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_read_dtc_fault_counter(self, step: dict, index: int) -> StepResult:
        save_as = step.get("save_as")
        try:
            resp = await self._resolve_tester(step).read_dtcs_fault_counter()
            if save_as:
                self.variables[save_as] = resp.raw
            return StepResult(
                index=index, action="read_dtc_fault_counter",
                params={"record_count": len(resp.records)},
                success=True,
                response_pdu=_hex(resp.raw),
                saved_var=save_as,
            )
        except NrcError as e:
            return StepResult(
                index=index, action="read_dtc_fault_counter", params={},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_read_dtc_permanent(self, step: dict, index: int) -> StepResult:
        save_as = step.get("save_as")
        expect_count = step.get("dtc_count")
        try:
            resp = await self._resolve_tester(step).read_dtcs_permanent()
            if save_as:
                self.variables[save_as] = resp.raw
            count = len(resp.dtcs)
            mismatch = expect_count is not None and count != expect_count
            return StepResult(
                index=index, action="read_dtc_permanent",
                params={"dtc_count": count},
                success=not mismatch,
                response_pdu=_hex(resp.raw),
                saved_var=save_as,
                error=(
                    f"Expected {expect_count} permanent DTC(s), ECU reported {count}"
                    if mismatch else None
                ),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="read_dtc_permanent", params={},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    # ── [Xaloqi/EDS#388] DTC records and [Xaloqi/EDS#654] I/O control ─────────

    def _config_did_lengths(self) -> Dict[int, int]:
        """DID -> data_length from the merged diagnostics_config, for 0x04."""
        out: Dict[int, int] = {}
        for d in self.config.get("dids") or []:
            try:
                out[_did_int(str(d["id"]))] = int(d.get("data_length", 1))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _config_extdata_lengths(self) -> Dict[int, int]:
        """Record number -> data bytes from the merged dtc_extended_data."""
        out: Dict[int, int] = {}
        for e in self.config.get("dtc_extended_data") or []:
            try:
                rec = int(str(e["record_number"]), 0)
                out[rec] = 1 if e.get("content") == "occurrence_counter" else int(e["length"])
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _record_count_result(self, action: str, params: dict, count: Optional[int],
                             expect: Optional[int], raw: bytes, save_as: Optional[str],
                             note: Optional[str] = None) -> StepResult:
        mismatch = expect is not None and count != expect
        error = None
        if mismatch:
            error = (f"Expected {expect} record(s), ECU reported "
                     + (f"{count}" if count is not None else "records whose lengths are unknown"))
        elif note:
            params["note"] = note
        return StepResult(index=0, action=action, params=params, success=not mismatch,
                          response_pdu=_hex(raw), saved_var=save_as, error=error)

    async def _step_read_dtc_snapshot(self, step: dict, index: int) -> StepResult:
        """0x19 0x03 without `dtc`; 0x19 0x04 with `dtc` (`record`, default 0xFF).

        `save_as` keeps the response (0x03) or the record bytes after
        DTCAndStatusRecord (0x04: empty when nothing is stored, so
        `assert length: 0` checks that). `record_count` asserts the number of
        (DTC, record) pairs (0x03) or records (0x04)."""
        save_as = step.get("save_as")
        expect = step.get("record_count")
        tester = self._resolve_tester(step)
        try:
            if "dtc" not in step:
                resp = await tester.read_dtc_snapshot_ids()
                if save_as:
                    self.variables[save_as] = resp.raw
                params = {"records": [f"0x{r.code:06X}/0x{r.record_number:02X}" for r in resp.records]}
                res = self._record_count_result("read_dtc_snapshot", params, len(resp.records),
                                                expect, resp.raw, save_as)
            else:
                code = int(str(step["dtc"]), 16) if isinstance(step["dtc"], str) else int(step["dtc"])
                rec = _parse_byte(step.get("record", 0xFF))
                resp = await tester.read_dtc_snapshot(code, rec, self._config_did_lengths())
                if save_as:
                    self.variables[save_as] = resp.payload
                params = {
                    "dtc": f"0x{resp.code:06X}", "record": f"0x{rec:02X}",
                    "status": f"0x{resp.status_mask:02X}",
                    "records": {f"0x{r.record_number:02X}":
                                ({f"0x{d:04X}": v.hex() for d, v in r.dids.items()}
                                 if r.dids is not None else r.data.hex())
                                for r in resp.records},
                }
                res = self._record_count_result(
                    "read_dtc_snapshot", params, len(resp.records) if resp.complete else None,
                    expect, resp.raw, save_as,
                    None if resp.complete else "DID lengths unknown: records not split "
                                               "(merge the ECU's diagnostics_config.yaml)")
            res.index = index
            return res
        except NrcError as e:
            return StepResult(index=index, action="read_dtc_snapshot", params={},
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_read_dtc_stored_data(self, step: dict, index: int) -> StepResult:
        """0x19 0x05 with `record` (0x01-0xFE, default 0xFF = all records).

        `save_as` keeps the bytes after `59 05` (empty when nothing is stored,
        so `assert length: 0` checks that). `record_count` asserts the number
        of (record, DTC) entries; an empty record is 0, not an error. The DID
        lengths come from the merged config's `dids`. An unknown number is
        NRC 0x31, a build without stored-data records NRC 0x12: both are
        reachable with `expect_nrc`."""
        save_as = step.get("save_as")
        expect = step.get("record_count")
        tester = self._resolve_tester(step)
        try:
            rec = _parse_byte(step.get("record", 0xFF))
            resp = await tester.read_dtc_stored_data(rec, self._config_did_lengths())
            if save_as:
                self.variables[save_as] = resp.payload
            params = {
                "record": f"0x{rec:02X}",
                "records": [{"record": f"0x{e.record_number:02X}", "dtc": f"0x{e.code:06X}",
                             "status": f"0x{e.status_mask:02X}",
                             "dids": {f"0x{d:04X}": v.hex() for d, v in e.dids.items()}}
                            for e in resp.entries],
            }
            res = self._record_count_result(
                "read_dtc_stored_data", params, len(resp.entries) if resp.complete else None,
                expect, resp.raw, save_as,
                None if resp.complete else "DID lengths unknown: records not split "
                                           "(merge the ECU's diagnostics_config.yaml)")
            res.index = index
            return res
        except NrcError as e:
            return StepResult(index=index, action="read_dtc_stored_data", params={},
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_read_dtc_extdata(self, step: dict, index: int) -> StepResult:
        """0x19 0x06 with `dtc` (`record`, default 0xFF); 0x1A with
        `supported: true` and `record`; otherwise 0x16 with `record`.

        `save_as` keeps the record bytes after DTCAndStatusRecord (0x06), the
        entries after the echoed record number (0x16) or the response (0x1A).
        `record_count` asserts records (0x06), DTCs (0x16, 0x1A)."""
        save_as = step.get("save_as")
        expect = step.get("record_count")
        tester = self._resolve_tester(step)
        lengths = self._config_extdata_lengths()
        try:
            if "dtc" in step:
                code = int(str(step["dtc"]), 16) if isinstance(step["dtc"], str) else int(step["dtc"])
                rec = _parse_byte(step.get("record", 0xFF))
                resp = await tester.read_dtc_extdata(code, rec, lengths)
                if save_as:
                    self.variables[save_as] = resp.payload
                params = {"sub_fn": "0x06", "dtc": f"0x{resp.code:06X}", "record": f"0x{rec:02X}",
                          "status": f"0x{resp.status_mask:02X}",
                          "records": {f"0x{r.record_number:02X}": r.data.hex() for r in resp.records}}
                count = len(resp.records) if resp.complete else None
            elif "record" not in step:
                return StepResult(index=index, action="read_dtc_extdata", params={}, success=False,
                                  error="read_dtc_extdata needs 'dtc' (0x06) or 'record' "
                                        "(0x16, or 0x1A with supported: true)")
            elif step.get("supported"):
                rec = _parse_byte(step["record"])
                resp = await tester.read_dtc_extdata_supported(rec)
                if save_as:
                    self.variables[save_as] = resp.raw
                params = {"sub_fn": "0x1A", "record": f"0x{rec:02X}",
                          "dtcs": [f"0x{d.code:06X}" for d in resp.dtcs]}
                count = len(resp.dtcs)
            else:
                rec = _parse_byte(step["record"])
                resp = await tester.read_dtc_extdata_by_record(rec, lengths.get(rec))
                if save_as:
                    self.variables[save_as] = resp.payload
                params = {"sub_fn": "0x16", "record": f"0x{rec:02X}",
                          "entries": {f"0x{e.code:06X}": e.data.hex() for e in resp.entries}}
                count = len(resp.entries) if resp.complete else None
            res = self._record_count_result(
                "read_dtc_extdata", params, count, expect, resp.raw, save_as,
                None if count is not None else "record lengths unknown: not split "
                                               "(merge the ECU's diagnostics_config.yaml)")
            res.index = index
            return res
        except NrcError as e:
            return StepResult(index=index, action="read_dtc_extdata", params={},
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_io_control(self, step: dict, index: int) -> StepResult:
        """0x2F InputOutputControlByIdentifier: `did`, `param` (a name of
        IO_CONTROL_PARAMS or a byte), `data` (controlState, hex or ${var}).
        `save_as` keeps the controlState the ECU echoes."""
        did_str = str(step.get("did", ""))
        save_as = step.get("save_as")
        param_raw = step.get("param", "short_term_adjustment")
        param = IO_CONTROL_PARAMS.get(param_raw) if isinstance(param_raw, str) else None
        if param is None:
            try:
                param = _parse_byte(param_raw)
            except (TypeError, ValueError):
                return StepResult(index=index, action="io_control",
                                  params={"did": did_str, "param": param_raw}, success=False,
                                  error=f"io_control param must be one of "
                                        f"{sorted(IO_CONTROL_PARAMS)} or a byte, got {param_raw!r}")
        data_raw = step.get("data", "")
        resolved = interpolate(data_raw, self.variables) if data_raw != "" else b""
        data = resolved if isinstance(resolved, bytes) else _parse_hex(str(resolved))
        params = {"did": did_str, "param": f"0x{param:02X}", "data": data.hex()}
        try:
            resp = await self._resolve_tester(step).io_control(_did_int(did_str), param, data)
            if save_as:
                self.variables[save_as] = resp.control_state
            params["control_state"] = resp.control_state.hex()
            return StepResult(index=index, action="io_control", params=params, success=True,
                              response_pdu=_hex(resp.raw), saved_var=save_as)
        except NrcError as e:
            return StepResult(index=index, action="io_control", params=params,
                              success=False, nrc=e.nrc, nrc_name=e.name, error=str(e))

    async def _step_routine(self, step: dict, index: int) -> StepResult:
        rid_str  = step.get("id", "0xFF00")
        sub_fn   = step.get("sub_fn", "start")
        save_as  = step.get("save_as")
        rid      = int(rid_str, 16)

        if sub_fn not in ROUTINE_SUB_FN_MAP:
            return StepResult(
                index=index, action="routine",
                params={"id": rid_str, "sub_fn": sub_fn},
                success=False,
                error=(
                    f"Unknown routine sub_fn: '{sub_fn}'. "
                    f"Valid: {sorted(ROUTINE_SUB_FN_MAP)}"
                ),
            )
        ctrl = ROUTINE_SUB_FN_MAP[sub_fn]

        try:
            resp = await self._resolve_tester(step).routine_control(rid, ctrl)
            if save_as and resp.status_record:
                self.variables[save_as] = resp.status_record
            return StepResult(
                index=index, action="routine",
                params={"id": rid_str, "sub_fn": sub_fn},
                success=True, response_pdu=_hex(resp.raw), saved_var=save_as,
            )
        except NrcError as e:
            return StepResult(
                index=index, action="routine",
                params={"id": rid_str, "sub_fn": sub_fn},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_request_download(self, step: dict, index: int) -> StepResult:
        addr = int(step.get("memory_address", "0x00000000"), 0)
        size_raw = step.get("memory_size", "0")
        resolved = interpolate(size_raw, self.variables)
        size = int.from_bytes(resolved, "big") if isinstance(resolved, bytes) else int(str(resolved), 0)

        try:
            resp = await self._resolve_tester(step).request_download(addr, size)
            return StepResult(
                index=index, action="request_download",
                params={"memory_address": hex(addr), "memory_size": size},
                success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="request_download",
                params={"memory_address": hex(addr), "memory_size": size},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_request_upload(self, step: dict, index: int) -> StepResult:
        addr = int(step.get("memory_address", "0x00000000"), 0)
        size_raw = step.get("memory_size", "0")
        resolved = interpolate(size_raw, self.variables)
        size = int.from_bytes(resolved, "big") if isinstance(resolved, bytes) else int(str(resolved), 0)

        try:
            resp = await self._resolve_tester(step).request_upload(addr, size)
            return StepResult(
                index=index, action="request_upload",
                params={"memory_address": hex(addr), "memory_size": size},
                success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="request_upload",
                params={"memory_address": hex(addr), "memory_size": size},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_transfer_data(self, step: dict, index: int) -> StepResult:
        file_path = step.get("file", "")
        if not file_path or not os.path.exists(file_path):
            return StepResult(
                index=index, action="transfer_data",
                params={"file": file_path}, success=False,
                error=f"Firmware file not found: '{file_path}'",
            )

        addr = int(step.get("memory_address", "0x00000000"), 0)
        firmware = Path(file_path).read_bytes()
        block_size = self.config.get("safeboot", {}).get("max_block_length", 0xFFF)

        try:
            resp = await self._resolve_tester(step).transfer_firmware(
                data=firmware,
                memory_address=addr,
                block_size=block_size,
            )
            return StepResult(
                index=index, action="transfer_data",
                params={"file": file_path, "memory_address": hex(addr), "total_bytes": len(firmware)},
                success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="transfer_data",
                params={"file": file_path, "memory_address": hex(addr), "total_bytes": len(firmware)},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_transfer_exit(self, step: dict, index: int) -> StepResult:
        try:
            resp = await self._resolve_tester(step).transfer_exit()
            return StepResult(
                index=index, action="request_transfer_exit",
                params={}, success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="request_transfer_exit",
                params={}, success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_ecu_reset(self, step: dict, index: int) -> StepResult:
        reset_str = step.get("reset_type", "soft")
        wait_ms   = step.get("wait_ms", 2000)
        if reset_str not in RESET_TYPE_MAP:
            return StepResult(
                index=index, action="ecu_reset",
                params={"reset_type": reset_str, "wait_ms": wait_ms}, success=False,
                error=f"Unknown reset_type: {reset_str!r}. Valid: {sorted(RESET_TYPE_MAP)}")
        reset_type = RESET_TYPE_MAP[reset_str]

        try:
            tester = self._resolve_tester(step)
            resp = await tester.reset(reset_type)
            params: Dict[str, Any] = {"reset_type": reset_str, "wait_ms": wait_ms}
            if wait_ms > 0:
                await asyncio.sleep(wait_ms / 1000.0)
                # The restart ended a DoIP connection, with or without closing
                # it. wait_ms: 0 leaves the new one to await_ecu.
                try:
                    await tester.reconnect()
                except (UdsError, OSError, asyncio.TimeoutError) as e:
                    # The reset itself worked. The next step fails, or is await_ecu.
                    params["reconnect_error"] = str(e) or type(e).__name__
            return StepResult(
                index=index, action="ecu_reset",
                params=params,
                success=True, response_pdu=_hex(resp.raw),
            )
        except NrcError as e:
            return StepResult(
                index=index, action="ecu_reset",
                params={"reset_type": reset_str, "wait_ms": wait_ms},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_read_periodic(self, step: dict, index: int) -> StepResult:
        """0x2A: start, collect on the periodic CAN ID for a window, stop, assert.

        Assertions (all optional), per periodic DID: min_count / max_count of
        messages in the window; interval_ms with tolerance_pct (default 30):
        the median gap between messages; payload_length of every message's
        data (after the pDID); payload_min / payload_max on its value as a
        big-endian integer (payload_signed: true for two's complement).
        save_as keeps the data of every message, pDID stripped, in arrival
        order, for the assert step (length, contains).
        """
        rate = _periodic_rate(step.get("rate"))
        pids = _periodic_dids(step.get("dids"))
        window_ms = step.get("window_ms", 1000)
        can_id_raw = step.get("periodic_can_id")
        if can_id_raw is None:
            can_id_raw = (self.config.get("can") or {}).get("periodic_tx_can_id")
        if can_id_raw is None:
            return StepResult(
                index=index, action="read_periodic", params={}, success=False,
                error="No periodic CAN ID: set 'periodic_can_id' on the step or "
                      "can.periodic_tx_can_id in the config (the ECU has no default)")
        can_id = int(str(can_id_raw), 0)
        save_as = step.get("save_as")
        params = {"rate": rate, "dids": [f"0xF2{p:02X}" for p in pids],
                  "window_ms": window_ms, "periodic_can_id": f"0x{can_id:X}"}
        req = _hex(bytes([0x2A, rate]) + bytes(pids))

        try:
            resp = await self._resolve_tester(step).read_periodic(
                rate, pids, window_ms / 1000.0, can_id)
        except NrcError as e:
            return StepResult(
                index=index, action="read_periodic", params=params, success=False,
                request_pdu=req, nrc=e.nrc, nrc_name=e.name, error=str(e))

        errors = []
        counts = {}
        medians = {}
        signed = bool(step.get("payload_signed", False))
        for pid in pids:
            fs = resp.frames_for(pid)
            counts[pid] = len(fs)
            tag = f"0xF2{pid:02X}"
            if "min_count" in step and len(fs) < step["min_count"]:
                errors.append(f"{tag}: {len(fs)} message(s) in {window_ms:g} ms, expected at least {step['min_count']}")
            if "max_count" in step and len(fs) > step["max_count"]:
                errors.append(f"{tag}: {len(fs)} message(s) in {window_ms:g} ms, expected at most {step['max_count']}")
            if "interval_ms" in step:
                gaps = sorted(resp.intervals_ms(pid))
                if not gaps:
                    errors.append(f"{tag}: {len(fs)} message(s), too few to measure an interval")
                else:
                    mid = len(gaps) // 2
                    med = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
                    medians[tag] = round(med, 2)
                    want, tol = step["interval_ms"], step.get("tolerance_pct", 30)
                    if abs(med - want) > want * tol / 100.0:
                        errors.append(f"{tag}: median interval {med:.1f} ms, expected {want:g} ms +/-{tol:g}%")
            for f in fs:
                if "payload_length" in step and len(f.data) != step["payload_length"]:
                    errors.append(f"{tag}: payload {len(f.data)} byte(s), expected {step['payload_length']}")
                    break
            for f in fs:
                v = int.from_bytes(f.data, "big", signed=signed)
                if "payload_min" in step and v < step["payload_min"]:
                    errors.append(f"{tag}: payload {v} below payload_min {step['payload_min']}")
                    break
                if "payload_max" in step and v > step["payload_max"]:
                    errors.append(f"{tag}: payload {v} above payload_max {step['payload_max']}")
                    break
        params["count"] = resp.count
        if medians:
            params["median_interval_ms"] = medians
        if save_as:
            self.variables[save_as] = b"".join(f.data for f in resp.frames)
        return StepResult(
            index=index, action="read_periodic", params=params,
            success=not errors, request_pdu=req, response_pdu=_hex(resp.raw),
            saved_var=save_as, error="; ".join(errors) if errors else None)

    async def _step_inject_fault(self, step: dict, index: int) -> StepResult:
        """0x31 0x01 to a test routine that faults the ECU: no final answer is the pass.

        Silence passes, and so does a responsePending (0x78) that no final
        response follows. A positive or a negative response fails the step: the
        ECU is still running, so nothing was injected. Silence alone does not
        prove a fault (an ECU that is switched off is silent too): follow it
        with await_ecu and a check of what the ECU reports.
        """
        rid = _routine_id(step.get("routine"))
        fault_class = _parse_byte(step.get("class"))
        params: Dict[str, Any] = {"routine": f"0x{rid:04X}", "class": f"0x{fault_class:02X}"}
        pdu = bytes([0x31, 0x01]) + rid.to_bytes(2, "big") + bytes([fault_class])
        tester = self._resolve_tester(step)
        sent = time.monotonic()
        try:
            resp = await tester.raw_request(pdu)
        except NrcError as e:
            return StepResult(
                index=index, action="inject_fault", params=params, success=False,
                request_pdu=_hex(pdu), nrc=e.nrc, nrc_name=e.name, error=str(e))
        except UdsTimeoutError:
            self._fault_sent[step.get("ecu")] = sent
            return StepResult(index=index, action="inject_fault", params=params,
                              success=True, request_pdu=_hex(pdu))
        return StepResult(
            index=index, action="inject_fault", params=params, success=False,
            request_pdu=_hex(pdu), response_pdu=_hex(resp),
            error=f"The ECU answered {resp.hex(' ').upper()}: it did not fault")

    async def _step_await_ecu(self, step: dict, index: int) -> StepResult:
        """TesterPresent (3E 00) every poll_ms until 7E 00, at most timeout_ms.

        recovery_ms, also in save_as (4 bytes, big-endian), is the time until
        the ECU answers UDS again: from the request of the last inject_fault on
        this ECU, else from the start of this step. It is an upper bound: as
        coarse as poll_ms, and never less than the response timeout that
        inject_fault waits for silence (polls: 1 means the ECU was back by then).

        Over DoIP a new connection is opened when the ECU closed the old one or
        has not answered on it for AWAIT_ECU_QUIET_S, so recovery_ms can be up
        to that much later than the ECU.
        """
        timeout_ms = step.get("timeout_ms", AWAIT_ECU_TIMEOUT_MS)
        poll_ms    = step.get("poll_ms", AWAIT_ECU_POLL_MS)
        save_as    = step.get("save_as")
        params: Dict[str, Any] = {"timeout_ms": timeout_ms, "poll_ms": poll_ms}
        tester   = self._resolve_tester(step)
        t_start  = time.monotonic()
        fault_at = self._fault_sent.pop(step.get("ecu"), None)
        deadline = t_start + timeout_ms / 1000.0
        last     = "no answer"
        polls    = 0
        # Since when the current connection has been silent.
        quiet_since = t_start if fault_at is None else fault_at

        while (now := time.monotonic()) < deadline:
            polls += 1
            try:
                if (getattr(tester._bus, "connection_lost", False)
                        or (polls > 1 and now - quiet_since >= AWAIT_ECU_QUIET_S)):
                    await asyncio.wait_for(tester.reconnect(AWAIT_ECU_CONNECT_S), deadline - now)
                    quiet_since = time.monotonic()
                # wait_for: a 0x78 to 3E 00 would otherwise wait P2*, past the deadline.
                resp = await asyncio.wait_for(
                    tester.raw_request(b"\x3E\x00", timeout=min(poll_ms / 1000.0, deadline - now)),
                    timeout=max(0.0, deadline - time.monotonic()))
            except (UdsError, OSError, asyncio.TimeoutError) as e:
                # Not up yet: silent, a negative response, or a transport that
                # reports the other side as gone.
                if not isinstance(e, (UdsTimeoutError, asyncio.TimeoutError)):
                    last = f"{type(e).__name__}: {e}"
                if isinstance(e, NrcError):
                    quiet_since = time.monotonic()  # it answers: the connection is good
                await asyncio.sleep(max(0.0, min(now + poll_ms / 1000.0, deadline) - time.monotonic()))
                continue
            since = t_start if fault_at is None else fault_at
            recovery_ms = (time.monotonic() - since) * 1000.0
            params["recovery_ms"] = round(recovery_ms, 1)
            params["measured_from"] = "await_ecu" if fault_at is None else "inject_fault"
            params["polls"] = polls
            if save_as:
                self.variables[save_as] = min(round(recovery_ms), 0xFFFFFFFF).to_bytes(4, "big")
            return StepResult(index=index, action="await_ecu", params=params, success=True,
                              response_pdu=_hex(resp), saved_var=save_as)

        params["polls"] = polls
        error = (f"No positive TesterPresent response in {timeout_ms:g} ms "
                 f"({polls} requests; last: {last})")
        return StepResult(index=index, action="await_ecu", params=params, success=False,
                          error=error)

    async def _step_tester_present(self, step: dict, index: int) -> StepResult:
        suppress = step.get("suppress", False)
        try:
            resp = await self._resolve_tester(step).tester_present(suppress_response=suppress)
            return StepResult(
                index=index, action="tester_present",
                params={"suppress": suppress}, success=True,
                response_pdu=_hex(resp.raw) if not suppress else None,
            )
        except NrcError as e:
            return StepResult(
                index=index, action="tester_present",
                params={"suppress": suppress},
                success=False, nrc=e.nrc, nrc_name=e.name, error=str(e),
            )

    async def _step_delay(self, step: dict, index: int) -> StepResult:
        ms = step.get("ms", 500)
        await asyncio.sleep(ms / 1000.0)
        return StepResult(index=index, action="delay", params={"ms": ms}, success=True)

    async def _step_assert(self, step: dict, index: int) -> StepResult:
        variable = step.get("variable")
        if variable not in self.variables:
            return StepResult(
                index=index, action="assert", params=step, success=False,
                error=f"Variable '{variable}' not set",
            )

        value  = self.variables[variable]
        errors = []

        if "length" in step and len(value) != step["length"]:
            errors.append(f"length {len(value)} != expected {step['length']}")

        if "contains" in step:
            needle = _parse_hex(step["contains"])
            if needle not in value:
                errors.append(f"value does not contain {step['contains']}")

        if step.get("not_nrc") and len(value) >= 3 and value[0] == 0x7F:
            nrc = value[2]
            errors.append(f"value is NRC 0x{nrc:02X} ({NRC_NAMES.get(nrc, '?')})")

        return StepResult(
            index=index, action="assert", params={"variable": variable},
            success=len(errors) == 0,
            error="; ".join(errors) if errors else None,
        )

    async def _step_foreach_did(self, step: dict, index: int) -> StepResult:
        min_session  = step.get("min_session", "default")
        expect_ok    = step.get("expect_ok", True)
        save_results = step.get("save_results", False)

        session_order = ["default", "extended", "programming"]
        min_idx = session_order.index(min_session) if min_session in session_order else 0

        dids = self.config.get("dids", [])
        readable = [
            d for d in dids
            if "read" in d.get("access", [])
            and session_order.index(d.get("min_session", "default")) <= min_idx
        ]

        if not readable:
            return StepResult(
                index=index, action="foreach_did",
                params={"min_session": min_session, "did_count": 0},
                success=True,
            )

        passed = failed = 0
        for did in readable:
            did_str = did.get("id", "")
            did_id  = _did_int(did_str)
            try:
                resp = await self._resolve_tester(step).read_did(did_id)
                passed += 1
                if save_results:
                    key = f"did_{did_str.replace('0x', '').upper()}"
                    self.variables[key] = resp.data
            except NrcError:
                failed += 1

        ok = failed == 0 if expect_ok else True
        return StepResult(
            index=index, action="foreach_did",
            params={
                "min_session": min_session,
                "did_count": len(readable),
                "passed": passed,
                "failed": failed,
            },
            success=ok,
            error=f"{failed}/{len(readable)} DIDs returned NRC" if failed and expect_ok else None,
        )

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _step_label(step: dict) -> str:
        action = step.get("action", "?")
        if action == "session":
            return f"session({step.get('value', '?')})"
        if action == "security_access":
            return f"security_access(level={step.get('level', '?')})"
        if action == "read_did":
            return f"read_did({step.get('did', '?')})"
        if action == "write_did":
            return f"write_did({step.get('did', '?')})"
        if action == "read_memory_by_address":
            return f"read_memory({step.get('address', '?')},{step.get('size', '?')}B)"
        if action == "write_memory_by_address":
            return f"write_memory({step.get('address', '?')})"
        if action == "foreach_did":
            return f"foreach_did({step.get('min_session', 'default')})"
        if action == "ecu_reset":
            return f"ecu_reset({step.get('reset_type', 'soft')})"
        if action == "routine":
            return f"routine({step.get('id', '?')},{step.get('sub_fn', '?')})"
        if action == "delay":
            return f"delay({step.get('ms', 500)}ms)"
        if action == "inject_fault":
            return f"inject_fault({step.get('routine', '?')},{step.get('class', '?')})"
        if action == "authenticate":
            mode = step.get("mode", "normal")
            extra = "" if mode == "normal" else f",{mode}"
            return f"authenticate({step.get('role') or Path(str(step.get('cert', '?'))).stem}{extra})"
        # Plugin actions may attach a `step_label(step) -> str` attribute to
        # their handler for a richer terminal label.
        plugin_handler = _plugins.get_runner_actions().get(action)
        label_fn = getattr(plugin_handler, "step_label", None)
        if callable(label_fn):
            return label_fn(step)
        return action

    def _print_outcome(self, result: StepResult) -> None:
        if result.skipped:
            reason = result.error or "not applicable on this transport"
            print(col(YELLOW, "→ SKIP") + f"  {reason}")
            return
        if result.success:
            extra = ""
            if result.action == "foreach_did":
                p = result.params.get("passed", 0)
                t = result.params.get("did_count", 0)
                extra = f"{p}/{t} OK"
            elif result.action == "await_ecu":
                extra = f"{result.params.get('recovery_ms', 0):.0f} ms"
            print(col(GREEN, f"→ {'OK ' + extra:<12}") + f" ({result.duration_ms:.0f} ms)")
        else:
            err = result.error or "failed"
            if result.nrc:
                err = f"NRC 0x{result.nrc:02X} ({result.nrc_name or '?'})"
            print(col(RED, "→ FAIL") + f"  {err}")

# ---------------------------------------------------------------------------
# Config / campaign loading
# ---------------------------------------------------------------------------

def load_yaml(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        print(f"ERROR: File not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(p, encoding="utf-8") as fh:
        try:
            data = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            print(f"ERROR: YAML parse error in {path}: {exc}", file=sys.stderr)
            sys.exit(1)
    if not isinstance(data, dict):
        print(f"ERROR: {path} root must be a YAML mapping", file=sys.stderr)
        sys.exit(1)
    return data


def merge_configs(diagnostics_config: dict, campaign: dict) -> dict:
    """
    Merge a campaign YAML into a config dict.

    Campaign's 'jobs:' block takes precedence; everything else (dids, dtcs,
    can/interface settings) comes from the config file. Works with both EDS
    diagnostics_config.yaml and standalone testlab_config.yaml.
    """
    merged = dict(diagnostics_config)
    merged["jobs"] = campaign.get("jobs", {})
    # Campaign metadata may override
    if "metadata" in campaign:
        merged.setdefault("metadata", {}).update(campaign["metadata"])
    return merged

# ---------------------------------------------------------------------------
# Main async runner
# ---------------------------------------------------------------------------


async def run_campaign(
    config: dict,
    config_path: str,
    jobs_to_run: List[str],
    interface: str,
    rx_id: int,
    tx_id: int,
    timeout: float,
    verbose: bool,
    virtual: bool,
    someip_virtual: bool = False,
    someip_host_override: Optional[str] = None,
    shared_ecu_state: bool = False,
    sim_from_config: bool = False,
    keepalive: bool = True,
    sim_model=None,
) -> List[JobResult]:
    """Run one or more jobs and return all JobResults.

    shared_ecu_state (virtual mode only): carry the simulated ECU's
    session/security/DTC state across jobs, like a real ECU that is not
    power-cycled between jobs. Default is a fresh EcuState per job so
    --all results are deterministic and independent of job order.

    sim_from_config (virtual mode only): build the simulated ECU's DIDs and
    routines from `config` (an EDS diagnostics_config.yaml) instead of the
    built-in set, so per-DID and per-routine rules apply (TestLab#95).

    sim_model (virtual mode only): an xaloqi.sim.EcuModel to use as is; it
    takes priority over sim_from_config. testlab-run builds one by default
    since 1.7.0 (see _virtual_ecu_model); this function keeps the built-in set
    unless told otherwise.

    keepalive (real interfaces): send TesterPresent every 2 s (default). False
    lets the ECU's S3 timer run out during a `delay` step, e.g. to check what
    the ECU does when the session times out (Xaloqi/EDS#654).
    """

    if virtual:
        # In-process VirtualBus — no hardware needed. Primarily for CI.
        from xaloqi.sim import EcuModel, EcuState, run_on_bus

        model = sim_model if sim_model is not None else (
            EcuModel.from_config(config) if sim_from_config else None)
        tester_bus, ecu_bus = VirtualBus.pair("campaign")
        # The simulated ECU's state lives in a one-slot box so it can be
        # replaced between jobs. Without isolation, security unlock and DTC
        # state bleed from one job into the next and --all results depend on
        # job order (validation report Bug 10).
        state_box = {"state": EcuState(model)}
        stop  = asyncio.Event()
        task  = asyncio.create_task(run_on_bus(ecu_bus, state_box, stop, tx_id, verbose))

        if len(jobs_to_run) > 1 and not shared_ecu_state:
            print("  ECU state: fresh per job "
                  "(pass --shared-ecu-state to carry state across jobs)\n")

        results = []
        try:
            async with UdsTester(
                tester_bus, rx_id=tx_id, tx_id=rx_id,
                keepalive=False, verbose=verbose
            ) as tester:
                for i, job_name in enumerate(jobs_to_run):
                    if i > 0 and not shared_ecu_state:
                        state_box["state"] = EcuState(model)
                    executor = CampaignExecutor(
                        config, config_path, tester, verbose,
                        someip_virtual=someip_virtual,
                        someip_host_override=someip_host_override,
                    )
                    results.append(await executor.execute_job(job_name))
        finally:
            stop.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return results

    else:
        # SocketCAN / real hardware
        # rx_id/tx_id in config are ECU-perspective; UdsTester uses tester-perspective:
        # tester.rx_id = ECU tx_id, tester.tx_id = ECU rx_id
        async with UdsTester(
            interface, rx_id=tx_id, tx_id=rx_id,
            timeout=timeout, keepalive=keepalive, verbose=verbose,
        ) as tester:
            results = []
            for job_name in jobs_to_run:
                executor = CampaignExecutor(
                    config, config_path, tester, verbose,
                    someip_virtual=someip_virtual,
                    someip_host_override=someip_host_override,
                )
                results.append(await executor.execute_job(job_name))
            return results

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _virtual_ecu_model(args, config: dict):
    """The simulated ECU's model for a --virtual run, and the notice to print.

    Since 1.7.0 (TestLab#95): --sim-description wins; otherwise a --config with
    a `dids:` list is the model, and an SOVD ECU has none. Since 1.8.0 (TestLab#178) there is no
    built-in DID set to fall back on: a config without `dids:` is an error.
    Returns (model, notice). Raises ValueError with a message for the user on
    a bad model source.
    """
    from xaloqi.sim import EcuModel

    if args.sim_description:
        return (EcuModel.from_description(args.sim_description),
                f"virtual ECU: DIDs and routines from {args.sim_description}")
    if (config.get("ecu", {}).get("transport") == "sovd"
            or (config.get("sovd") or {}).get("base_url")):
        # No UDS goes to this ECU: the jobs are SOVD requests (TestLab#178).
        return None, "virtual ECU: none (ecu.transport is sovd; the jobs send no UDS)"
    if config.get("dids"):
        return (EcuModel.from_config(config, source=str(args.config)),
                f"virtual ECU: DIDs and routines from {args.config}")
    raise ValueError(
        "--virtual builds the simulated ECU from the config's `dids:` list, and "
        f"{args.config} has none. Add a `dids:` list (an EDS diagnostics_config.yaml "
        "or a testlab_config.yaml has one), or pass --sim-description eds_description.json. "
        "The built-in DID set (--sim-builtin) was removed in TestLab 1.8.0.")


# ---------------------------------------------------------------------------
# RTOS comparison (P3-C)
# ---------------------------------------------------------------------------

def _write_junit(args, all_results, jobs: dict) -> None:
    from xaloqi.junit import write_junit
    source = args.campaign or args.config or args.workspace or "campaign"
    write_junit(args.junit, all_results, jobs, Path(source).stem,
                CampaignExecutor._step_label)
    print(f"  JUnit results: {args.junit}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=f"Xaloqi TestLab Campaign Runner v{RUNNER_VERSION}"
    )
    parser.add_argument("--workspace", default=None,
                        help="Path to testlab_workspace.yaml (multi-ECU topology). "
                             "When set, --config is optional.")
    parser.add_argument("--config",   default=None,
                        help="Path to diagnostics_config.yaml (EDS) or testlab_config.yaml (standalone).")
    parser.add_argument("--campaign", default=None,
                        help="Path to campaign YAML (contains 'jobs:' block). "
                             "If omitted, reads jobs from --config directly.")
    parser.add_argument("--job",      default=None,
                        help="Name of the job to run")
    parser.add_argument("--all",      action="store_true",
                        help="Run all jobs in the campaign")
    parser.add_argument("--shared-ecu-state", action="store_true",
                        help="Virtual mode only: carry the simulated ECU's "
                             "session/security/DTC state across jobs, like a "
                             "real ECU that is not power-cycled between jobs. "
                             "Default: fresh ECU state per job (deterministic, "
                             "order-independent results).")
    parser.add_argument("--list",     action="store_true",
                        help="List available jobs and exit")
    parser.add_argument("--dry-run",  action="store_true",
                        help="Validate job schema without connecting to ECU")
    parser.add_argument("--interface", default="vcan0",
                        help="SocketCAN interface (default: vcan0)")
    parser.add_argument("--virtual",  action="store_true",
                        help="Use in-process VirtualBus + ECU simulator (no hardware)")
    parser.add_argument("--sim-from-config", action="store_true",
                        help="With --virtual: require the simulated ECU's model from --config "
                             "(fail if it has no `dids:` list). The default since 1.7.0 "
                             "whenever --config has one.")
    parser.add_argument("--sim-description", default=None, metavar="eds_description.json",
                        help="With --virtual: build the simulated ECU from an "
                             "eds_description.json (EDS codegen --description): DIDs "
                             "including the stack's own, routines, DTC records and the "
                             "ECU's service table. Takes priority over --config's `dids:`.")
    parser.add_argument("--timeout",  type=float, default=0.15,
                        help="UDS response timeout in seconds (default: 0.15)")
    parser.add_argument("--verbose",  action="store_true",
                        help="Log every CAN frame")
    parser.add_argument("--no-keepalive", action="store_true",
                        help="Do not send TesterPresent in the background (real "
                             "interfaces), so a delay step can let the S3 timer expire")
    parser.add_argument("--json",     default=None, metavar="OUTPUT",
                        help="Write JSON results to this file")
    parser.add_argument("--junit",    default=None, metavar="OUTPUT",
                        help="Write JUnit XML results to this file: one testsuite per job, "
                             "one testcase per step")
    parser.add_argument("--rtos",     default=None, metavar="A,B",
                        help="RTOS comparison mode: comma-separated names, e.g. zephyr,freertos. "
                             "Runs the same job(s) on two targets and diffs the results.")
    parser.add_argument("--rtos-interfaces", default=None, metavar="IF_A,IF_B",
                        help="CAN interfaces for each RTOS target, e.g. vcan0,vcan1 "
                             "(default: vcan0,vcan0 — same interface). Ignored with --virtual.")
    parser.add_argument("--rtos-out", default=None, metavar="FILE",
                        help="Write RTOS comparison HTML report to this file (optional).")
    parser.add_argument("--someip-virtual", action="store_true",
                        help="Use VirtualSomeIpBus instead of real network for SOME/IP actions (for CI).")
    parser.add_argument("--someip-host", default=None, metavar="HOST",
                        help="Override SOME/IP target host for all someip_* actions.")

    args = parser.parse_args()

    print(col(BOLD, f"\nXaloqi TestLab Campaign Runner v{RUNNER_VERSION}"))
    print(col(BOLD, "─" * 65))

    # Refuse to run the CLI against a different library version (TestLab#28)
    check_library_version()

    # No license gate here: the free tier (--virtual) is free by design, and
    # pro transports/features enforce licensing inside xaloqi-tester-pro.

    # Multi-ECU workspace mode is provided by xaloqi-tester-pro
    workspace_mode = _plugins.get_runner_hook("workspace") if args.workspace else None
    if args.workspace and workspace_mode is None:
        print(_plugins.pro_missing_message("runner_hooks", "workspace"), file=sys.stderr)
        return 1

    # --workspace mode: load workspace + optional campaign config
    if args.workspace and not args.config:
        # Pure workspace mode: load a stub config with no jobs
        # (jobs come from the campaign file)
        diagnostics_cfg = {}
        config_path_str = args.workspace
    elif args.config:
        diagnostics_cfg = load_yaml(args.config)
        config_path_str = args.config
    else:
        print("ERROR: --config or --workspace is required", file=sys.stderr)
        return 1

    # Load configs

    if args.campaign:
        campaign_cfg = load_yaml(args.campaign)
        config = merge_configs(diagnostics_cfg, campaign_cfg)
    else:
        config = diagnostics_cfg

    jobs = config.get("jobs", {})

    for flag, used in (("--sim-from-config", args.sim_from_config),
                       ("--sim-description", args.sim_description)):
        if used and not args.virtual:
            print(f"ERROR: {flag} needs --virtual", file=sys.stderr)
            return 1
    if args.sim_from_config and not config.get("dids"):
        print("ERROR: --sim-from-config needs a --config with a `dids:` list "
              "(an EDS diagnostics_config.yaml); this one has none.", file=sys.stderr)
        return 1

    # -- list mode ------------------------------------------------------------
    if args.list:
        meta = config_metadata(config)
        if args.workspace:
            print(f"  Workspace: {args.workspace}")
        else:
            print(f"  Config: {args.config}")
        if args.campaign:
            print(f"  Campaign:  {args.campaign}")
        if not args.workspace:
            print(f"  ECU: {format_ecu_identity(meta)}")
        else:
            try:
                ws_cfg = workspace_mode.load_workspace(args.workspace)
                ecu_names = ", ".join(e.name for e in ws_cfg.ecus)
                print(f"  ECUs:      {ecu_names}")
            except Exception:
                pass
        if not jobs:
            print("  No 'jobs:' block found.")
            return 0
        print(f"\n  Available jobs ({len(jobs)}):\n")
        for name, defn in jobs.items():
            desc  = defn.get("description", "")
            steps = len(defn.get("steps", []))
            print(f"    {col(CYAN, name)}")
            if desc:
                print(f"      {desc.strip()[:80]}")
            print(f"      {steps} steps, on_failure: {defn.get('on_failure', 'abort')}")
        print()
        return 0

    # -- dry-run mode ---------------------------------------------------------
    if args.dry_run:
        ws_cfg_for_dry = None
        if args.workspace:
            print(f"  Workspace: {args.workspace}")
            try:
                ws_cfg_for_dry = workspace_mode.load_workspace(args.workspace)
                ecu_names = ", ".join(e.name for e in ws_cfg_for_dry.ecus)
                print(f"  ECUs:      {ecu_names}")
            except Exception as exc:
                print(col(RED, f"  Workspace ERROR: {exc}"), file=sys.stderr)
                return 1
        else:
            print(f"  Config:  {args.config}")
        if args.campaign:
            print(f"  Campaign:  {args.campaign}")
        print(f"  Mode:    dry-run (no ECU connection)\n")
        job_filter = args.job if not args.all else None
        rc = dry_run_config(config, job_filter, workspace_config=ws_cfg_for_dry)
        if rc == 0:
            print(f"\n  {col(GREEN, 'All validations passed.')}")
        return rc

    # -- determine jobs to run ------------------------------------------------
    if args.all:
        jobs_to_run = list(jobs.keys())
    elif args.job:
        if args.job not in jobs:
            print(f"ERROR: Job '{args.job}' not found. Available: {list(jobs.keys())}",
                  file=sys.stderr)
            return 1
        jobs_to_run = [args.job]
    else:
        parser.print_help()
        print("\nERROR: Specify --job <name>, --all, --list, or --dry-run", file=sys.stderr)
        return 1

    # -- validate the campaign before touching the ECU ------------------------
    # Schema validation used to run ONLY under --dry-run, so a normal run
    # never checked the campaign at all -- which is how a misspelled
    # assertion key reached execution and silently passed (#4). Validate the
    # jobs we are about to run, and refuse to run an invalid campaign.
    schema_errors: List[str] = []
    for _name in jobs_to_run:
        schema_errors.extend(validate_job_schema(_name, jobs[_name]))
    _print_job_warnings(jobs_to_run, jobs)
    if schema_errors:
        print(col(RED, "FAIL") + "  Campaign validation errors:", file=sys.stderr)
        for _err in schema_errors:
            print(f"       {_err}", file=sys.stderr)
        print(
            "\n  Refusing to run an invalid campaign. "
            "Fix the errors above, or re-check with --dry-run.",
            file=sys.stderr,
        )
        return 1

    # -- resolve rx/tx IDs from config ----------------------------------------
    # Support both EDS format (can.rx_can_id / can.tx_can_id) and standalone
    # testlab_config.yaml format (top-level rx_id / tx_id).
    can_section = diagnostics_cfg.get("can", {})

    def _parse_id(s, default):
        try:
            return int(str(s), 0)
        except (ValueError, TypeError):
            return default

    rx_id = _parse_id(
        can_section.get("rx_can_id") or diagnostics_cfg.get("rx_id"),
        0x7DF,
    )
    tx_id = _parse_id(
        can_section.get("tx_can_id") or diagnostics_cfg.get("tx_id"),
        0x7E8,
    )

    # -- workspace mode -------------------------------------------------------
    if args.workspace:
        if args.all:
            jobs_to_run_ws = list(jobs.keys()) if jobs else []
        elif args.job:
            jobs_to_run_ws = [args.job]
        else:
            print("ERROR: Specify --job <name> or --all with --workspace", file=sys.stderr)
            return 1

        try:
            all_results = asyncio.run(workspace_mode.run_workspace_campaign(
                workspace_path=args.workspace,
                config=config if "config" in dir() else {},
                config_path=args.workspace,
                jobs_to_run=jobs_to_run_ws,
                timeout=args.timeout,
                verbose=args.verbose,
                someip_virtual=args.someip_virtual,
                someip_host_override=args.someip_host,
                # Only when set, so a pro build that predates it still runs.
                **({"virtual": True} if args.virtual else {}),
            ))
        except TransportError as exc:
            # Same shape as the single-ECU path below: a workspace ECU with
            # e.g. interface: vcan0 needs a real (or vcan-kernel-module)
            # SocketCAN device even when --someip-virtual only virtualizes
            # the SOME/IP half — this path had no handler at all before,
            # so that failure surfaced as a raw traceback instead of the
            # same clean one-liner every other transport failure gets.
            print(f"\nERROR: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            from xaloqi.tester.exceptions import LicenseError
            if isinstance(exc, LicenseError):
                print(f"\n{exc}", file=sys.stderr)
                return 1
            raise

        overall_rc = 0 if all(r.success for r in all_results) else 1

        if args.json:
            output = {
                "schema_version":    JSON_SCHEMA_VERSION,
                "runner_version":    RUNNER_VERSION,
                "workspace_path":    args.workspace,
                "generated_at":      datetime.now(timezone.utc).isoformat(),
                "runs":              [r.to_dict() for r in all_results],
            }
            out_path = Path(args.json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(output, fh, indent=2)
            print(f"  JSON results: {args.json}")

        if args.junit:
            _write_junit(args, all_results, jobs)

        if len(all_results) > 1:
            passed = sum(1 for r in all_results if r.success)
            print(col(BOLD, f"\nSummary: {passed}/{len(all_results)} jobs passed\n"))

        return overall_rc

    # -- run ------------------------------------------------------------------

    if args.rtos:
        if args.junit:
            print("ERROR: --junit is not supported with --rtos", file=sys.stderr)
            return 1
        # ── RTOS comparison mode (xaloqi-tester-pro) ─────────────────────────
        rtos_mode = _plugins.get_runner_hook("rtos")
        if rtos_mode is None:
            print(_plugins.pro_missing_message("runner_hooks", "rtos"), file=sys.stderr)
            return 1
        return rtos_mode.cli_run(
            args, config=config, jobs_to_run=jobs_to_run, rx_id=rx_id, tx_id=tx_id,
        )

    # ── Normal (non-RTOS) run ─────────────────────────────────────────────────
    sim_model = None
    if args.virtual:
        try:
            sim_model, notice = _virtual_ecu_model(args, config)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR: cannot build the virtual ECU from "
                  f"{args.sim_description or args.config}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return 1
        print(f"  {notice}")
    try:
        all_results = asyncio.run(run_campaign(
            config=config,
            config_path=args.config,
            jobs_to_run=jobs_to_run,
            interface=args.interface,
            rx_id=rx_id,
            tx_id=tx_id,
            timeout=args.timeout,
            verbose=args.verbose,
            virtual=args.virtual,
            someip_virtual=args.someip_virtual,
            someip_host_override=args.someip_host,
            shared_ecu_state=args.shared_ecu_state,
            sim_from_config=args.sim_from_config,
            keepalive=not args.no_keepalive,
            sim_model=sim_model,
        ))
    except TransportError as exc:
        # e.g. a real-hardware run without xaloqi-tester-pro installed
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        from xaloqi.tester.exceptions import LicenseError
        if isinstance(exc, LicenseError):
            print(f"\n{exc}", file=sys.stderr)
            return 1
        raise

    overall_rc = 0 if all(r.success for r in all_results) else 1

    # -- JSON output ----------------------------------------------------------
    if args.json:
        output = {
            "schema_version":    JSON_SCHEMA_VERSION,
            "runner_version":    RUNNER_VERSION,
            "config_path":       args.config,
            "generated_at":      datetime.now(timezone.utc).isoformat(),
            "runs":              [r.to_dict() for r in all_results],
        }
        out_path = Path(args.json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(output, fh, indent=2)
        print(f"  JSON results: {args.json}")

    if args.junit:
        _write_junit(args, all_results, jobs)

    if len(all_results) > 1:
        passed = sum(1 for r in all_results if r.success)
        print(col(BOLD, f"\nSummary: {passed}/{len(all_results)} jobs passed\n"))

    return overall_rc


if __name__ == "__main__":
    sys.exit(main())
