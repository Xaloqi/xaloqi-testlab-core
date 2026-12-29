# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""The simulator's request handling, tied to the real EDS stack.

test_sim_acl.py ties the session / security gates. This ties what comes after
the gate: length (NRC 0x13), sub-function (0x12), value (0x31), sequence
(0x24 / 0x73), session transitions (0x22) and the suppress bit. The fixture
holds the compiled stack's answer, as a class (positive / none / NRC:xx), for
each probe. The simulator must give the same class.

Each probe runs twice: with the model of the config the stack was built from
(fixtures/basic_ecu_diagnostics_config.yaml, what testlab-run builds by default
since 1.7.0), and with the simulator's own built-in DID set (no model: `xaloqi-sim` without
--config, `--demo`, workspace mode). `testlab-run --sim-builtin` is gone (1.8.0, #178); the set stays.

Where the simulator deliberately differs, the probe is listed in _KNOWN (both
runs) or _BUILTIN_ONLY with the decision behind it. A listed probe must still
differ (strict), so the entry is removed when the difference is fixed.

Origin: TestLab#94 and #96; the model run since #95.
"""
import json
from pathlib import Path

import pytest

from xaloqi import sim
from xaloqi.tester._security import derive_key

_FIX = Path(__file__).parent / "fixtures"
_PROBES = json.loads((_FIX / "stack_request_probes.json").read_text())["probes"]
_MODEL = sim.EcuModel.from_config(_FIX / "basic_ecu_diagnostics_config.yaml")

# Every reason names the decision behind the difference.
_MEMORY_MAP = ("the memory map is the target ECU's; decided: the simulator takes any 0x34 "
               "address (#95)")
_DID_MODEL = "per-DID / per-routine rules need the ECU config; decided: the model-less simulator only (#95)"

# probe name -> reason. Names are the fixture's.
_KNOWN: dict[str, str] = {}
# The built-in set is not the stack's config: it writes any DID and answers
# every routine. Decided for the model-less simulator (#95).
_BUILTIN_ONLY: dict[str, str] = {n: _DID_MODEL for n in (
    "2E 000000", "2E 010000", "2E 030000", "31 000000", "31 010000", "31 030000", "27 both levels, write")}
_KNOWN["34 outside memory"] = _MEMORY_MAP


def _known(name: str, model) -> str | None:
    return _KNOWN.get(name) or (None if model is not None else _BUILTIN_ONLY.get(name))


def _unlock(state, level=1):
    seed = sim.handle_request(bytes([0x27, 2 * level - 1]), state, False)
    assert seed[0] == 0x67, seed.hex()
    key = derive_key(bytes(seed[2:]), level, quiet=True)
    assert sim.handle_request(bytes([0x27, 2 * level]) + key, state, False)[0] == 0x67


def _klass(rsp) -> str:
    if rsp is None:
        return "none"
    return f"NRC:{rsp[2]:02X}" if rsp[0] == 0x7F else "pos"


def _run(probe, model) -> str:
    state = sim.EcuState(model)
    for step in probe["steps"]:
        if step.startswith("UNLOCK"):
            _unlock(state, int(step[6:] or 1))
        else:
            sim.handle_request(bytes.fromhex(step.replace(" ", "")), state, False)
    return _klass(sim.handle_request(bytes.fromhex(probe["request"]), state, False))


@pytest.mark.parametrize("model", [_MODEL, None], ids=["model", "builtin"])
@pytest.mark.parametrize("probe", _PROBES, ids=lambda p: p["name"])
def test_request_shape_matches_stack(probe, model):
    got = _run(probe, model)
    reason = _known(probe["name"], model)
    if reason is not None:
        assert got != probe["stack"], (
            f"{probe['name']!r} now matches the stack ({got}); remove it from _KNOWN ({reason})")
        pytest.xfail(reason)
    assert got == probe["stack"], f"stack answers {probe['stack']}, simulator {got}"
