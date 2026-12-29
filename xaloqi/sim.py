#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
xaloqi/sim.py — UDS ECU simulator for Xaloqi TestLab.

The free tier's engine: a complete simulated UDS ECU that runs with nothing
but Python. Three ways to use it:

    # Zero-install demo — in-process VirtualBus, no CAN stack, no hardware:
    xaloqi-sim --demo

    # In-process ECU for campaign runs (what testlab-run --virtual does):
    from xaloqi.sim import EcuState, handle_request, run_on_bus

    # SocketCAN process on vcan0 (requires xaloqi-tester-pro; this is the
    # ECU container in the Docker Compose stack):
    xaloqi-sim --interface vcan0 [--rx-id 0x7DF] [--tx-id 0x7E8]

    # DIDs, routines and DTCs of a real ECU instead of the built-in set
    # (TestLab#95). testlab-run builds this model by default when --config has
    # a `dids:` list (a UDS --virtual run without one is an error since 1.8.0):
    xaloqi-sim --config diagnostics_config.yaml --interface vcan0
    xaloqi-sim --description ecu.eds_description.json --interface vcan0
    testlab-run --virtual --config diagnostics_config.yaml ...

Environment:
    ECU_INTERFACE   CAN interface (default: vcan0)
    ECU_RX_ID       Tester sends to this ID (default: 0x7DF)
    ECU_TX_ID       ECU responds on this ID (default: 0x7E8)
    ECU_VERBOSE     Set to "1" to log every frame
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import logging
from dataclasses import dataclass
from pathlib import Path

from xaloqi.tester._isotp import IsoTpEngine
from xaloqi.tester._security import derive_key
from xaloqi.tester import _plugins

logging.basicConfig(
    level=logging.DEBUG if os.environ.get("ECU_VERBOSE") == "1" else logging.INFO,
    format="%(asctime)s [ECU] %(levelname)s %(message)s",
)
log = logging.getLogger("ecu_sim")

_engine = IsoTpEngine()


# ---------------------------------------------------------------------------
# ECU state
# ---------------------------------------------------------------------------

# Simulated flash memory region — matches harness_flash_mock.c base address.
_MEM_BASE: int = 0x08020000
_MEM_SIZE: int = 4096


_SESSION_NUM = {"default": 0x01, "programming": 0x02, "extended": 0x03,
                "safety": 0x04, "safety_system": 0x04}

# DIDs the EDS stack serves itself on every ECU (EDS tools/uds_services.yaml
# stack_dids; core/uds_core_dids.c): the active session and the UDS version.
_DID_ACTIVE_SESSION = 0xF186
_DID_UDS_VERSION = 0xFF00
_UDS_VERSION = bytes([0x03, 0x00, 0x00, 0x00])   # as the v1.35.0 stack answers

# DTCSeverity bytes, as EDS codegen maps `severity:` (_DTC_SEVERITY_BYTES and its
# aliases). "immediate" and "information" are the standalone testlab_config.yaml
# words for the same two ends of the scale.
_DTC_SEVERITY = {"none": 0x01, "maintenance_only": 0x21, "check_at_next_halt": 0x41,
                 "check_immediately": 0x81}
_DTC_SEVERITY_ALIAS = {"immediate_display": "check_immediately", "critical": "check_immediately",
                       "check_at_next_halt_ecu_reset": "check_at_next_halt",
                       "high": "check_at_next_halt", "medium": "maintenance_only",
                       "low": "none", "no_sub_function": "none",
                       "immediate": "check_immediately", "information": "none"}
# statusOfDTC of a configured DTC at start-up and after a clear: testNotCompleted
# SinceLastClear + testNotCompletedThisOperationCycle (bits 4 and 6).
_DTC_STATUS_CLEARED = 0x50


def _num(v) -> int:
    return v if isinstance(v, int) else int(str(v), 0)


def _session(v) -> int:
    return _SESSION_NUM[str(v).lower()] if str(v).lower() in _SESSION_NUM else _num(v)


def _severity(v) -> int:
    if isinstance(v, int) or str(v).lower().startswith("0x"):
        return _num(v)
    name = str(v).lower()
    return _DTC_SEVERITY.get(_DTC_SEVERITY_ALIAS.get(name, name), 0x41)


@dataclass(frozen=True)
class DidSpec:
    length: int
    readable: bool = True
    writable: bool = False
    min_session: int = 0x01
    read_level: int = 0
    write_level: int = 0
    io_control: bool = False            # SID 0x2F may control it
    io_level: int = 0                   # SecurityAccess level 0x2F needs
    write_range: tuple | None = None    # (min, max) a 0x2E value must lie in
    stack: bool = False                 # served by the EDS stack itself (F186, FF00)
    default: bytes | None = None        # `default_value:` of the config, if any


@dataclass(frozen=True)
class RoutineSpec:
    min_session: int = 0x01
    level: int = 0
    support: frozenset = frozenset({"start", "stop", "results"})


@dataclass(frozen=True)
class DtcSpec:
    severity: int = 0x41
    snapshots: frozenset = frozenset()      # DTCSnapshot record numbers
    extended: frozenset = frozenset()       # DTCExtendedData record numbers
    stored: frozenset = frozenset()         # DTCStoredData record numbers (0x19 0x05)
    # Extended-data records with `content: aging_counter` (EDS#827): always
    # stored, 1 byte, the DTC's aging counter. The simulator runs no operation
    # cycles, so the counter stays 0 ("0 before the first failure").
    aging: frozenset = frozenset()


class EcuModel:
    """One ECU's DIDs, routines and DTCs, from its EDS config or description.

    Two sources: ``from_config`` (the EDS ``diagnostics_config.yaml``, or a
    standalone ``testlab_config.yaml``) and ``from_description`` (the
    ``eds_description.json`` codegen writes, 1.1.0, which also carries the
    ECU's service table). Without a model the simulator keeps its built-in DID
    set, has no DTCs and answers every routine.

    With one it applies what the EDS stack applies after the access table:
    unknown / read-only DID (0x31), session too low (0x31), data length (0x13),
    SecurityAccess level (0x33), write range (0x31), routine sub-functions
    (0x12), results before start (0x24); periodic (0xF2xx) and IO-controlled
    DIDs for 0x2A / 0x2F, and the 0x2A messages on `can.periodic_tx_can_id`; the configured DTCs and their snapshot and
    extended-data record numbers for 0x19. Tied to the compiled stack by
    core/tests/test_sim_config_model.py (TestLab#95, #102).
    """

    def __init__(self, dids: dict[int, DidSpec], routines: dict[int, RoutineSpec],
                 dtcs: dict[int, DtcSpec] | None = None,
                 services: dict[int, tuple[frozenset, int]] | None = None,
                 functional_group: int | None = None, source: str = "",
                 periodic_can_id: int | None = None,
                 periodic_can_id_known: bool = False) -> None:
        self.dids = dids
        self.routines = routines
        self.dtcs = dtcs or {}
        # sid -> (sessions, security level), the ECU's own access table; None
        # keeps the EDS default table (SERVICE_ACL).
        self.services = services
        self.functional_group = functional_group   # WWH-OBD group: enables 0x19 0x55
        self.source = source
        # CAN ID the 0x2A periodic messages go out on (`can.periodic_tx_can_id`);
        # None, as on the stack, means a request that would schedule one is 0x22,
        # but only where the source says: a config knows its CAN IDs, an
        # eds_description.json does not carry them (answers 0x2A, sends nothing).
        self.periodic_can_id = periodic_can_id
        self.periodic_can_id_known = periodic_can_id_known

    @property
    def has_extended_data(self) -> bool:
        return any(d.extended for d in self.dtcs.values())

    @property
    def has_stored_data(self) -> bool:
        return any(d.stored for d in self.dtcs.values())

    @staticmethod
    def _add_stack_dids(dids: dict[int, DidSpec]) -> None:
        dids.setdefault(_DID_ACTIVE_SESSION, DidSpec(length=1, stack=True))
        dids.setdefault(_DID_UDS_VERSION, DidSpec(length=len(_UDS_VERSION), stack=True))

    @classmethod
    def from_config(cls, config, source: str = "") -> "EcuModel":
        """Build from a parsed config dict, or the path of a diagnostics_config.yaml."""
        if isinstance(config, (str, os.PathLike)):
            import yaml
            source = source or str(config)
            config = yaml.safe_load(Path(config).read_text()) or {}

        dids = {}
        for d in config.get("dids") or []:
            access = {str(a).lower() for a in d.get("access", ["read"])}
            rng = d.get("write_range")
            dids[_num(d["id"])] = DidSpec(
                # data_length defaults to 4, as EDS codegen does
                length=int(d.get("data_length", 4)), readable="read" in access, writable="write" in access,
                min_session=_session(d.get("min_session", "default")),
                read_level=int(d.get("read_security_level", 0)),
                write_level=int(d.get("write_security_level", 0)),
                io_control=bool(d.get("io_control", False)),
                io_level=int(d.get("write_security_level", 0)),   # 0x2F uses the write level
                write_range=(int(rng["min"]), int(rng["max"])) if isinstance(rng, dict) else None,
                default=bytes.fromhex(str(d["default_value"])[2:]) if d.get("default_value") else None)
        cls._add_stack_dids(dids)
        routines = {}
        for r in config.get("routines") or []:
            support = frozenset(str(x).lower() for x in r.get("support", ("start", "stop", "results")))
            routines[_num(r["id"])] = RoutineSpec(
                min_session=_session(r.get("min_session", "default")),
                level=int(r.get("security_level", 0)), support=support)
        snap_numbers = {s.get("name"): _num(s["record_number"])
                        for s in config.get("dtc_snapshots") or [] if "record_number" in s}
        # dtc_stored_data is the layout (EDS#734); a DTC's `stored_data` names
        # records of it, as EDS counts them (a number the layout lacks is no record).
        stored_numbers = {_num(s["record_number"])
                          for s in config.get("dtc_stored_data") or [] if "record_number" in s}
        aging_numbers = {_num(e["record_number"]) for e in config.get("dtc_extended_data") or []
                         if isinstance(e, dict) and "record_number" in e
                         and e.get("content") == "aging_counter"}
        dtcs = {}
        for t in config.get("dtcs") or []:
            if not isinstance(t, dict) or "code" not in t:
                continue
            extended = frozenset(_num(x) for x in t.get("extended_data") or [])
            dtcs[_num(t["code"])] = DtcSpec(
                severity=_severity(t.get("severity", "check_at_next_halt")),
                snapshots=frozenset(snap_numbers[n] for n in t.get("snapshots") or [] if n in snap_numbers),
                extended=extended,
                stored=frozenset(n for n in (_num(x) for x in t.get("stored_data") or [])
                                 if n in stored_numbers),
                aging=extended & aging_numbers)
        wwh = config.get("wwh_obd") or {}
        group = _num(wwh["functional_group"]) if isinstance(wwh, dict) and "functional_group" in wwh else None
        can = config.get("can") if isinstance(config.get("can"), dict) else {}
        periodic_id = _num(can["periodic_tx_can_id"]) if can.get("periodic_tx_can_id") else None
        return cls(dids, routines, dtcs, functional_group=group, source=source,
                   periodic_can_id=periodic_id, periodic_can_id_known=True)

    @classmethod
    def from_description(cls, description, source: str = "") -> "EcuModel":
        """Build from an ``eds_description.json`` (1.1.0), a dict or its path.

        Brings what the YAML cannot: the ECU's service table (a service the
        ECU does not have is 0x11; sessions and levels per service), and the
        stack's own DIDs as the description lists them (``served_by: stack``).
        It has no memory regions, maxBlockLength, attempt limits or WWH-OBD
        group; those stay the simulator's defaults (0x19 0x55 is 0x12).
        """
        if isinstance(description, (str, os.PathLike)):
            source = source or str(description)
            description = json.loads(Path(description).read_text())
        version = str(description.get("description_version", ""))
        if version.split(".")[0] != "1":
            raise ValueError(f"eds_description.json version {version or '?'}: "
                             "this simulator reads 1.x")

        dids = {}
        for d in description.get("dids") or []:
            access = {str(a).lower() for a in d.get("access", ["read"])}
            io = d.get("io_control")
            rng = d.get("write_range")
            dids[_num(d["id"])] = DidSpec(
                length=int(d["length"]), readable="read" in access, writable="write" in access,
                min_session=_session(d.get("min_session", "default")),
                read_level=int(d.get("read_security_level", 0)),
                write_level=int(d.get("write_security_level", 0)),
                io_control=isinstance(io, dict),
                io_level=int(io.get("security_level", 0)) if isinstance(io, dict) else 0,
                write_range=(int(rng["min"]), int(rng["max"])) if isinstance(rng, dict) else None,
                stack=d.get("served_by") == "stack")
        routines = {}
        for r in description.get("routines") or []:
            routines[_num(r["id"])] = RoutineSpec(
                min_session=_session(r.get("min_session", "default")),
                level=int(r.get("security_level", 0)),
                support=frozenset(str(x).lower() for x in r.get("support", ("start", "stop", "results"))))
        dtcs = {}
        for t in description.get("dtcs") or []:
            sev = t.get("severity_byte", t.get("severity", "check_at_next_halt"))
            dtcs[_num(t["code"])] = DtcSpec(
                severity=_severity(sev),
                snapshots=frozenset(_num(s["record_number"]) for s in t.get("snapshots") or []),
                extended=frozenset(_num(e["record_number"]) for e in t.get("extended_data") or []),
                stored=frozenset(_num(e["record_number"]) for e in t.get("stored_data") or []),
                aging=frozenset(_num(e["record_number"]) for e in t.get("extended_data") or []
                                if e.get("content") == "aging_counter"))
        services = None
        if description.get("services"):
            services = {_num(s["sid"]): (frozenset(_session(x) for x in s.get("sessions", [])),
                                         int(s.get("security_level", 0)))
                        for s in description["services"]}
        return cls(dids, routines, dtcs, services=services, source=source)


class EcuState:
    """Mutable ECU state shared across request handlers.

    `model` (an EcuModel) makes the DIDs, routines and DTCs those of a real
    ECU's config; None keeps the built-in set (TestLab#95). `clock` returns
    seconds (time.monotonic by default) for the SecurityAccess delay.
    """

    def __init__(self, model: "EcuModel | None" = None, clock=time.monotonic) -> None:
        self.model = model
        self.clock = clock
        # SecurityAccess attempt counter, ECU-wide like the stack's: kept across
        # session changes and ECUReset (EDS stores it in NVM), cleared by a
        # good key. `sa_delay_until` is the end of the delay after the last try.
        self.sa_failed_attempts: int = 0
        self.sa_delay_until: float | None = None
        self.routines_started: set[int] = set()
        self.session: int = 0x01          # DEFAULT
        self.unlocked_levels: set[int] = set()   # SecurityAccess levels unlocked
        self.pending_seed_level: int | None = None  # seed sent, key not yet received
        self.transfer: dict | None = None  # active 0x34 download: size, received, next_seq
        # 0x2A subscriptions: periodicDataIdentifier (low byte of 0xF2xx) ->
        # [interval in s, time the next message is due, on the state's clock]
        self.periodic: dict[int, list[float]] = {}
        self.dtcs: list[tuple[int, int]] = []          # (code, status_mask)
        self.fault_counters: dict[int, int] = {}       # code → fault detection counter
        self.permanent_dtcs: set[int] = set()          # codes marked permanent
        self.dids: dict[int, bytes] = {
            0xF190: b"1HGBH41JXMN109186",  # VIN (17 bytes)
            0xF18C: b"SIM00000001",          # ECU serial number
            0xF187: b"XALOQI-SIM-1.0  ",   # Part number
            0x2001: (3700).to_bytes(2, "big"),  # Cell voltage mV
        }
        if model is not None:
            builtin, self.dids = self.dids, {}
            for did, spec in model.dids.items():
                old = spec.default if spec.default is not None else builtin.get(did, b"")
                self.dids[did] = old if len(old) == spec.length else bytes(spec.length)
            if _DID_UDS_VERSION in model.dids and model.dids[_DID_UDS_VERSION].stack:
                self.dids[_DID_UDS_VERSION] = _UDS_VERSION
            # Every configured DTC exists from start-up, untested since the last
            # clear, as on the stack (19 0A lists them, 19 02 FF reports them).
            self.dtcs = [(code, _DTC_STATUS_CLEARED) for code in model.dtcs]
        self.memory: bytearray = bytearray(_MEM_SIZE)  # simulated flash buffer

    @property
    def security_unlocked(self) -> bool:
        """True when level 1 (the level every gated service asks for) is unlocked."""
        return 1 in self.unlocked_levels

    @security_unlocked.setter
    def security_unlocked(self, value: bool) -> None:
        self.unlocked_levels = {1} if value else set()
        if not value:
            self.pending_seed_level = None

    def relock(self) -> None:
        """What a session change does: relock SecurityAccess, forget a pending
        seed, abort a running download."""
        self.unlocked_levels = set()
        self.pending_seed_level = None
        self.transfer = None

    def reset(self) -> None:
        self.session = 0x01
        self.periodic.clear()
        self.routines_started.clear()
        self.relock()


# ---------------------------------------------------------------------------
# Access table (session / security gates)
# ---------------------------------------------------------------------------

_NON_DEFAULT = frozenset({0x02, 0x03, 0x04})
_PROGRAMMING = frozenset({0x02})

# service id -> (sessions the service is available in, needs SecurityAccess).
# Mirrors the default access table of the EDS stack (core/uds_access_table.c).
# The stack checks it after finding the service and before looking at the
# request, so a bare SID in the wrong session is 0x7F, not 0x13. Tied to the
# compiled stack by core/tests/test_sim_acl.py (TestLab#93). Services missing
# here are open in every session, like the stack's own rows for them.
# 0x14 ClearDiagnosticInformation is open in every session since EDS v1.34.0
# (EDS#724), so it is not listed.
SERVICE_ACL: dict[int, tuple[frozenset[int], bool]] = {
    0x23: (_PROGRAMMING, True),    # ReadMemoryByAddress
    0x27: (_NON_DEFAULT, False),   # SecurityAccess
    0x28: (_NON_DEFAULT, False),   # CommunicationControl
    0x2A: (_NON_DEFAULT, False),   # ReadDataByPeriodicIdentifier
    0x2E: (_NON_DEFAULT, True),    # WriteDataByIdentifier
    0x2F: (_NON_DEFAULT, True),    # InputOutputControlByIdentifier
    0x34: (_PROGRAMMING, True),    # RequestDownload
    0x35: (_PROGRAMMING, True),    # RequestUpload
    0x36: (_PROGRAMMING, True),    # TransferData
    0x37: (_PROGRAMMING, True),    # RequestTransferExit
    0x3D: (_PROGRAMMING, True),    # WriteMemoryByAddress
    0x85: (_NON_DEFAULT, False),   # ControlDTCSetting
}

# Services that honour the suppressPosRspMsgIndicationBit (bit 7 of the
# sub-function): a positive response is dropped, a negative one is still sent.
_SUPPRESSIBLE = frozenset({0x10, 0x11, 0x19, 0x27, 0x28, 0x3E, 0x85})

# The seed is fixed on purpose: a campaign that replays a recorded key must
# stay deterministic on --virtual. The EDS stack sends a fresh seed per request
# (so a captured key does not replay on the ECU), and an all-zero seed when the
# level is already unlocked, which the simulator also does. A campaign that
# checks seed freshness or key replay needs the real ECU (TestLab#96).
_SEED = bytes([0x47, 0xAB, 0x09, 0xBB])
_SEC_LEVELS = (1, 2)   # levels with a key: seed sub-functions 0x01, 0x03

# maxNumberOfBlockLength of the 0x34 answer, as the EDS stack's default
# (safeboot.max_block_length 256 + SID + blockSequenceCounter). A 0x36 carrying
# more than 256 data bytes is NRC 0x13, as on the stack.
_DOWNLOAD_MAX_BLOCK_LEN = 0x0102
_DOWNLOAD_MAX_BLOCK = bytes([0x74, 0x20]) + _DOWNLOAD_MAX_BLOCK_LEN.to_bytes(2, "big")

# SecurityAccess attempt limit and delay: the EDS defaults
# (GEN_SAFETY_MAX_SA_ATTEMPTS, GEN_SAFETY_SA_LOCKOUT_MS). Neither is in the
# YAML or the description, so the model does not change them.
_SA_MAX_ATTEMPTS = 3
_SA_DELAY_S = 10.0


def _acl_refusal(sid: int, state: "EcuState") -> bytes | None:
    """The negative response the access table gives, or None to let it through.

    A model built from an eds_description.json carries the ECU's own table: a
    service it does not list is 0x11. Otherwise the EDS default table applies.
    """
    services = state.model.services if state.model is not None else None
    if services is not None:
        if sid not in services:
            return bytes([0x7F, sid, 0x11])   # serviceNotSupported
        sessions, level = services[sid]
        if state.session not in sessions:
            return bytes([0x7F, sid, 0x7F])
        if level and level not in state.unlocked_levels:
            return bytes([0x7F, sid, 0x33])
        return None
    rule = SERVICE_ACL.get(sid)
    if rule is None:
        return None
    sessions, needs_unlock = rule
    if state.session not in sessions:
        return bytes([0x7F, sid, 0x7F])  # serviceNotSupportedInActiveSession
    if needs_unlock and not state.security_unlocked:
        return bytes([0x7F, sid, 0x33])  # securityAccessDenied
    return None


def _nrc(sid: int, code: int) -> bytes:
    return bytes([0x7F, sid, code])


def _sa_delay_active(state: "EcuState") -> bool:
    if state.sa_delay_until is None:
        return False
    if state.clock() >= state.sa_delay_until:
        state.sa_delay_until = None
        return False
    return True


def _sa_count_failure(state: "EcuState") -> bool:
    """Count a failed SecurityAccess attempt; True if it starts the delay."""
    state.sa_failed_attempts += 1
    if state.sa_failed_attempts >= _SA_MAX_ATTEMPTS:
        state.sa_failed_attempts = 0
        state.sa_delay_until = state.clock() + _SA_DELAY_S
        return True
    return False


# ---------------------------------------------------------------------------
# UDS request dispatcher
# ---------------------------------------------------------------------------

def handle_request(pdu: bytes, state: EcuState, verbose: bool) -> bytes | None:
    """
    Dispatch a UDS PDU and return the response PDU, or None for no response
    (e.g. TesterPresent with suppressPosRsp).

    Order of checks, as in the EDS stack: service known (else 0x11), access
    table (0x7F / 0x33), then the request itself (0x13 length, 0x12 sub-function,
    0x31 value), then the service's state (0x24 sequence, 0x22 conditions).
    """
    if not pdu:
        return None

    sid = pdu[0]

    refusal = _acl_refusal(sid, state)
    if refusal is not None:
        return refusal

    if sid in _SUPPRESSIBLE and len(pdu) >= 2 and pdu[1] & 0x80:
        resp = _dispatch(bytes([sid, pdu[1] & 0x7F]) + pdu[2:], state)
        return None if resp is not None and resp[0] == sid + 0x40 else resp
    return _dispatch(pdu, state)


def _dispatch(pdu: bytes, state: EcuState) -> bytes | None:
    sid = pdu[0]

    # 0x10 DiagnosticSessionControl
    if sid == 0x10:
        if len(pdu) < 2:
            return _nrc(0x10, 0x13)
        sub = pdu[1]
        if sub not in (0x01, 0x02, 0x03):  # session 0x04 is opt-in per ECU, off here
            return _nrc(0x10, 0x12)        # subFunctionNotSupported
        if len(pdu) != 2:                  # exact length, after the sub-function (EDS#722)
            return _nrc(0x10, 0x13)
        if state.session == 0x02 and sub == 0x03:
            return _nrc(0x10, 0x22)        # programming -> extended is not allowed
        # Every session change relocks SecurityAccess, not only the return to
        # default (ISO 14229-1:2026 §9.2.1; EDS SEC-DSC-RELOCK-01), and ends a
        # download (EDS#442).
        state.session = sub
        state.relock()
        if sub == 0x01:
            state.periodic.clear()         # back to default cancels every 0x2A subscription
        return bytes([0x50, sub, 0x00, 0x19, 0x01, 0xF4])

    # 0x11 ECUReset
    if sid == 0x11:
        if len(pdu) < 2:
            return _nrc(0x11, 0x13)
        if pdu[1] not in (0x01, 0x02, 0x03):
            return _nrc(0x11, 0x12)
        if len(pdu) != 2:                  # exact length (EDS#722)
            return _nrc(0x11, 0x13)
        state.reset()
        return bytes([0x51, pdu[1]])

    # 0x14 ClearDiagnosticInformation
    if sid == 0x14:
        if len(pdu) != 4:
            return _nrc(0x14, 0x13)
        group = int.from_bytes(pdu[1:4], "big")
        if group != 0xFFFFFF and group not in {code for code, _ in state.dtcs}:
            return _nrc(0x14, 0x31)
        if state.model is None:
            state.dtcs.clear()
        else:   # configured DTCs stay, back to "not tested since clear"
            state.dtcs = [(c, _DTC_STATUS_CLEARED if group in (0xFFFFFF, c) else st)
                          for c, st in state.dtcs]
            for c in list(state.fault_counters):
                if group in (0xFFFFFF, c):
                    del state.fault_counters[c]
            # permanent DTCs are not cleared by 0x14 (EDS: drive-cycle healing only)
        return bytes([0x54])

    # 0x19 ReadDTCInformation
    if sid == 0x19:
        if len(pdu) < 2:
            return _nrc(0x19, 0x13)
        return _read_dtc_information(pdu, state)

    # 0x22 ReadDataByIdentifier: one or more 2-byte DIDs. A DID the ECU does
    # not have is skipped; 0x31 only if none is supported (ISO 14229-1:2026
    # Figure 21, EDS#465).
    if sid == 0x22:
        if len(pdu) < 3 or (len(pdu) - 1) % 2:
            return _nrc(0x22, 0x13)
        out = bytearray([0x62])
        for i in range(1, len(pdu), 2):
            did_id = int.from_bytes(pdu[i:i + 2], "big")
            if did_id not in state.dids:
                continue
            spec = state.model.dids[did_id] if state.model else None
            if spec is not None:
                if not spec.readable or state.session < spec.min_session:
                    continue
                if spec.read_level and spec.read_level not in state.unlocked_levels:
                    return _nrc(0x22, 0x33)
            elif did_id == 0xF187 and not state.security_unlocked:
                return _nrc(0x22, 0x33)  # securityAccessDenied
            if spec is not None and spec.stack and did_id == _DID_ACTIVE_SESSION:
                out += pdu[i:i + 2] + bytes([state.session])
                continue
            out += pdu[i:i + 2] + state.dids[did_id]
        if len(out) == 1:
            return _nrc(0x22, 0x31)  # requestOutOfRange
        return bytes(out)

    # 0x23 ReadMemoryByAddress
    if sid == 0x23:
        if len(pdu) < 2:  # [SID, ALFID]; the ALFID is judged (0x31) before the fields' length (0x13)
            return bytes([0x7F, 0x23, 0x13])  # incorrectMessageLength
        alfid    = pdu[1]
        addr_len = alfid & 0x0F
        size_len = (alfid >> 4) & 0x0F
        if addr_len == 0 or addr_len > 4 or size_len == 0 or size_len > 4:
            return bytes([0x7F, 0x23, 0x31])  # requestOutOfRange
        if len(pdu) < 2 + addr_len + size_len:
            return bytes([0x7F, 0x23, 0x13])
        address = int.from_bytes(pdu[2:2 + addr_len], "big")
        size    = int.from_bytes(pdu[2 + addr_len:2 + addr_len + size_len], "big")
        if address < _MEM_BASE or address + size > _MEM_BASE + _MEM_SIZE:
            return bytes([0x7F, 0x23, 0x31])  # requestOutOfRange
        offset = address - _MEM_BASE
        return bytes([0x63]) + bytes(state.memory[offset:offset + size])

    # 0x27 SecurityAccess
    if sid == 0x27:
        if len(pdu) < 2:
            return _nrc(0x27, 0x13)
        sub = pdu[1]
        if sub % 2 == 1:
            # Seed request (odd sub-function)
            level = (sub + 1) // 2
            if level not in _SEC_LEVELS:
                return _nrc(0x27, 0x12)  # subFunctionNotSupported
            if _sa_delay_active(state):
                return _nrc(0x27, 0x37)  # requiredTimeDelayNotExpired
            if level in state.unlocked_levels:
                return bytes([0x67, sub]) + bytes(len(_SEED))  # already unlocked: zero seed
            state.pending_seed_level = level
            return bytes([0x67, sub]) + _SEED
        # Key response (even sub-function): needs a key after the sub-function
        if len(pdu) < 3:
            return _nrc(0x27, 0x13)
        level = sub // 2
        if _sa_delay_active(state) or state.pending_seed_level is None:
            return _nrc(0x27, 0x24)  # requestSequenceError: no seed was sent
        if state.pending_seed_level != level:
            # a key for another level than the seed's counts as a failed attempt,
            # but stays 0x24 until it starts the delay (EDS P4-SEC-01, EDS#487)
            state.pending_seed_level = None
            return _nrc(0x27, 0x36 if _sa_count_failure(state) else 0x24)
        state.pending_seed_level = None
        # quiet=True: this *is* the simulator checking its own key —
        # never a misconfigured-production-ECU situation (O-12).
        expected = derive_key(_SEED, level, quiet=True)
        received = pdu[2:] if len(pdu) - 2 == len(expected) else b""
        if received != expected:
            # invalidKey; the third failed attempt is exceededNumberOfAttempts
            # and starts the delay (ISO 14229-1:2026 Table 45; EDS#446)
            return _nrc(0x27, 0x36 if _sa_count_failure(state) else 0x35)
        state.sa_failed_attempts = 0
        state.unlocked_levels.add(level)
        return bytes([0x67, sub])

    # 0x28 CommunicationControl: controlType 0-3, communicationType validated
    # against ISO 14229-1:2026 Annex B Table B.1 (bits 1-0 = 0, or any of bits
    # 3-2 set, is 0x31). Exactly [SID, controlType, communicationType].
    if sid == 0x28:
        if len(pdu) < 2:
            return _nrc(0x28, 0x13)
        if pdu[1] > 0x03:
            return _nrc(0x28, 0x12)
        if len(pdu) != 3:
            return _nrc(0x28, 0x13)
        comm = pdu[2]
        if (comm & 0x03) == 0 or (comm & 0x0C):
            return _nrc(0x28, 0x31)
        return bytes([0x68, pdu[1]])

    # 0x2A ReadDataByPeriodicIdentifier. The periodic DIDs (0xF2xx) are the
    # model's; without a model there are none, so starting is out of range, as
    # on an EDS ECU with none configured. A periodic DID not readable in this
    # session is skipped, a security level not unlocked is 0x33 (EDS#466).
    # Scheduling needs the periodic CAN ID (`can.periodic_tx_can_id`), else
    # 0x22 as on the stack (EDS#546). The messages themselves are produced by
    # periodic_due(), which the serving loops call: UUDT [pDID, data] on that
    # CAN ID, no PCI byte, the first at once after the positive response.
    # The data is the DID's current value (the simulator has no live source).
    if sid == 0x2A:
        # Length before the transmissionMode value (EDS#722): only stopSending
        # (0x04) may come without a periodic DID.
        if len(pdu) < 2:
            return _nrc(0x2A, 0x13)
        if pdu[1] == 0x04:
            if len(pdu) == 2:
                state.periodic.clear()
            for pid in pdu[2:]:
                state.periodic.pop(pid, None)
            return bytes([0x6A])
        if len(pdu) < 3:
            return _nrc(0x2A, 0x13)
        if not 0x01 <= pdu[1] <= 0x03 or state.model is None:
            return _nrc(0x2A, 0x31)
        supported = []
        for pid in dict.fromkeys(pdu[2:]):
            spec = state.model.dids.get(0xF200 | pid)
            if spec is None or not spec.readable or state.session < spec.min_session:
                continue
            if spec.read_level and spec.read_level not in state.unlocked_levels:
                return _nrc(0x2A, 0x33)
            supported.append(pid)
        if not supported:
            return _nrc(0x2A, 0x31)
        if state.model.periodic_can_id is None and state.model.periodic_can_id_known:
            return _nrc(0x2A, 0x22)
        now = state.clock()
        for pid in supported:       # a re-subscribe changes the rate in place
            state.periodic[pid] = [_PERIODIC_INTERVAL_S[pdu[1]], now]
        return bytes([0x6A])

    # 0x2E WriteDataByIdentifier
    if sid == 0x2E:
        if len(pdu) < 4:
            return _nrc(0x2E, 0x13)
        did_id = int.from_bytes(pdu[1:3], "big")
        if state.model is not None:
            spec = state.model.dids.get(did_id)
            # The stack's order (ISO 14229-1:2026 Figure 27, EDS#449): DID
            # supported, then length, then security, then the write range.
            if spec is None or not spec.writable or state.session < spec.min_session:
                return _nrc(0x2E, 0x31)
            if len(pdu) - 3 != spec.length:
                return _nrc(0x2E, 0x13)
            if spec.write_level and spec.write_level not in state.unlocked_levels:
                return _nrc(0x2E, 0x33)
            if spec.write_range is not None and spec.length <= 4:
                value = int.from_bytes(pdu[3:], "big")
                if not spec.write_range[0] <= value <= spec.write_range[1]:
                    return _nrc(0x2E, 0x31)
        state.dids[did_id] = pdu[3:]
        return bytes([0x6E]) + pdu[1:3]

    # 0x2F InputOutputControlByIdentifier. The IO-controlled DIDs are the
    # model's (`io_control: true`); without a model there are none, so a
    # well-formed request is out of range, as on an EDS ECU with none. Checks
    # in the stack's order (Figure 30, EDS#467). The controlStatusRecord is the
    # application's on an ECU; the simulator answers the DID's current value
    # and changes nothing, as the EDS harness's stub does.
    if sid == 0x2F:
        if len(pdu) < 4:
            return _nrc(0x2F, 0x13)
        did_id, iocp, record = int.from_bytes(pdu[1:3], "big"), pdu[3], pdu[4:]
        spec = state.model.dids.get(did_id) if state.model is not None else None
        if (spec is None or not spec.io_control or iocp > 0x03
                or state.session < spec.min_session):
            return _nrc(0x2F, 0x31)
        if len(record) != (spec.length if iocp == 0x03 else 0):
            return _nrc(0x2F, 0x13)
        if spec.io_level and spec.io_level not in state.unlocked_levels:
            return _nrc(0x2F, 0x33)
        return bytes([0x6F]) + pdu[1:4] + state.dids[did_id]

    # 0x31 RoutineControl
    if sid == 0x31:
        if len(pdu) < 4:
            return bytes([0x7F, 0x31, 0x13])
        ctrl = pdu[1]
        rid = int.from_bytes(pdu[2:4], "big")
        if state.model is not None:
            spec = state.model.routines.get(rid)
            if spec is None or state.session < spec.min_session:
                return _nrc(0x31, 0x31)
            if spec.level and spec.level not in state.unlocked_levels:
                return _nrc(0x31, 0x33)
            kind = {0x01: "start", 0x02: "stop", 0x03: "results"}.get(ctrl)
            if kind is None or kind not in spec.support:
                return _nrc(0x31, 0x12)
            if kind == "results" and rid not in state.routines_started:
                return _nrc(0x31, 0x24)
            if kind == "start":
                state.routines_started.add(rid)
        # No routineStatusRecord: an EDS routine without one answers the
        # routine identifier only (TestLab#95 row `31 01 FF10`).
        return bytes([0x71, ctrl]) + pdu[2:4]

    # 0x34 RequestDownload
    if sid == 0x34:
        if len(pdu) < 3:
            return _nrc(0x34, 0x13)
        if pdu[1] != 0x00:                 # dataFormatIdentifier: no compression/encryption
            return _nrc(0x34, 0x31)
        alfid    = pdu[2]
        addr_len = alfid & 0x0F
        size_len = (alfid >> 4) & 0x0F
        if addr_len == 0 or addr_len > 4 or size_len == 0 or size_len > 4:
            return _nrc(0x34, 0x31)
        if len(pdu) != 3 + addr_len + size_len:
            return _nrc(0x34, 0x13)
        size = int.from_bytes(pdu[3 + addr_len:], "big")
        # No address check: the memory map is the target ECU's, which the
        # simulator cannot know, and the bundled examples download to 0x08000000.
        if size == 0:
            return _nrc(0x34, 0x31)
        if state.transfer is not None:
            return _nrc(0x34, 0x22)        # a download is already running
        state.transfer = {"size": size, "received": 0, "next_seq": 1}
        return _DOWNLOAD_MAX_BLOCK

    # 0x35 RequestUpload
    if sid == 0x35:
        if len(pdu) < 3:
            return _nrc(0x35, 0x13)
        # The request is judged as the stack does (core/uds_services/service_0x35.c):
        # dataFormatIdentifier 0x31, ALFID 0x31, exact length 0x13. A well-formed
        # request is accepted: the memory map is the target ECU's (as 0x34).
        if pdu[1] != 0x00:
            return _nrc(0x35, 0x31)
        addr_len = pdu[2] & 0x0F
        size_len = (pdu[2] >> 4) & 0x0F
        if addr_len == 0 or addr_len > 4 or size_len == 0 or size_len > 4:
            return _nrc(0x35, 0x31)
        if len(pdu) != 3 + addr_len + size_len:
            return _nrc(0x35, 0x13)
        # maxNumberOfBlockLength as 0x34: the stack's buffer capacity + 2
        # (core/uds_services/service_0x35.c)
        return bytes([0x75]) + _DOWNLOAD_MAX_BLOCK[1:]

    # 0x36 TransferData
    if sid == 0x36:
        if len(pdu) < 3:
            return _nrc(0x36, 0x13)
        t = state.transfer
        if t is None or t["received"] == t["size"]:
            return _nrc(0x36, 0x24)        # no download, or all data is in: only 0x37 is next
        seq = pdu[1]
        if seq == (t["next_seq"] - 1) & 0xFF and t["received"]:
            return bytes([0x76, seq])      # the previous block again: acknowledge
        if len(pdu) > _DOWNLOAD_MAX_BLOCK_LEN:
            return _nrc(0x36, 0x13)        # more than maxNumberOfBlockLength
        if seq != t["next_seq"]:
            return _nrc(0x36, 0x73)        # wrongBlockSequenceCounter
        if t["received"] + len(pdu) - 2 > t["size"]:
            return _nrc(0x36, 0x71)        # transferDataSuspended: more than announced
        t["received"] += len(pdu) - 2
        t["next_seq"] = (seq + 1) & 0xFF
        return bytes([0x76, seq])

    # 0x37 RequestTransferExit
    if sid == 0x37:
        t = state.transfer
        state.transfer = None              # an early 0x37 ends the download too
        if t is None or t["received"] != t["size"]:
            return _nrc(0x37, 0x24)        # nothing running, or not all data sent
        return bytes([0x77])

    # 0x3D WriteMemoryByAddress
    if sid == 0x3D:
        if len(pdu) < 2:  # [SID, ALFID]; the ALFID is judged (0x31) before the fields' length (0x13)
            return bytes([0x7F, 0x3D, 0x13])  # incorrectMessageLength
        alfid    = pdu[1]
        addr_len = alfid & 0x0F
        size_len = (alfid >> 4) & 0x0F
        if addr_len == 0 or addr_len > 4 or size_len == 0 or size_len > 4:
            return bytes([0x7F, 0x3D, 0x31])
        if len(pdu) < 2 + addr_len + size_len:
            return bytes([0x7F, 0x3D, 0x13])
        address  = int.from_bytes(pdu[2:2 + addr_len], "big")
        size     = int.from_bytes(pdu[2 + addr_len:2 + addr_len + size_len], "big")
        data     = pdu[2 + addr_len + size_len:]
        if address < _MEM_BASE or address + size > _MEM_BASE + _MEM_SIZE:
            return bytes([0x7F, 0x3D, 0x31])
        if len(data) != size:
            return bytes([0x7F, 0x3D, 0x13])
        offset = address - _MEM_BASE
        state.memory[offset:offset + size] = data
        return (bytes([0x7D, alfid])
                + address.to_bytes(addr_len, "big")
                + size.to_bytes(size_len, "big"))

    # 0x3E TesterPresent
    if sid == 0x3E:
        if len(pdu) < 2:
            return _nrc(0x3E, 0x13)
        if pdu[1] != 0x00:  # only subFunction 0x00 is valid
            return _nrc(0x3E, 0x12)  # subFunctionNotSupported
        if len(pdu) != 2:   # exact length (EDS#722)
            return _nrc(0x3E, 0x13)
        return bytes([0x7E, 0x00])

    # 0x85 ControlDTCSetting
    if sid == 0x85:
        if len(pdu) < 2:
            return _nrc(0x85, 0x13)
        if pdu[1] not in (0x01, 0x02):
            return _nrc(0x85, 0x12)
        return bytes([0xC5, pdu[1]])

    # Unknown SID
    return bytes([0x7F, sid, 0x11])  # serviceNotSupported



# ---------------------------------------------------------------------------
# 0x19 ReadDTCInformation, as the EDS stack serves it (core/uds_services/
# service_0x19.c, v1.35.0). Every sub-function has an exact request length
# (0x13 otherwise). 0x16 and 0x1A need extended-data records in the model,
# 0x55 a WWH-OBD functional group, 0x05 stored-data records; without them they
# are 0x12.
# The simulator never stores snapshot or extended data (an aging_counter
# record, always stored, reads 0: EDS#827), and never records a
# first / most recent failed or confirmed DTC, so those answers carry headers
# only. Tied to the stack by core/tests/test_sim_request_shape.py and
# test_sim_config_model.py (TestLab#102).
# ---------------------------------------------------------------------------

_AVAILABILITY_MASK = 0xFF
_DTC_FORMAT_ISO14229 = 0x01
_DTC_FORMAT_J2012_DA_04 = 0x04
_DTC_FUNCTIONAL_UNIT = 0x00
_19_LENGTH = {0x01: 3, 0x02: 3, 0x03: 2, 0x04: 6, 0x05: 3, 0x06: 6, 0x07: 4, 0x08: 4, 0x09: 5,
              0x0A: 2, 0x0B: 2, 0x0C: 2, 0x0D: 2, 0x0E: 2, 0x14: 2, 0x15: 2,
              0x16: 3, 0x1A: 3, 0x55: 3}


def _read_dtc_information(pdu: bytes, state: "EcuState") -> bytes:
    sub = pdu[1] & 0x7F
    model = state.model
    specs = model.dtcs if model is not None else {}
    group = model.functional_group if model is not None else None
    if sub not in _19_LENGTH:
        return _nrc(0x19, 0x12)
    # Checked before the length, as the stack does
    if sub in (0x16, 0x1A) and not (model is not None and model.has_extended_data):
        return _nrc(0x19, 0x12)
    if sub == 0x05 and not (model is not None and model.has_stored_data):
        return _nrc(0x19, 0x12)
    if sub == 0x55 and group is None:
        return _nrc(0x19, 0x12)
    if len(pdu) != _19_LENGTH[sub]:
        return _nrc(0x19, 0x13)

    fmt = _DTC_FORMAT_ISO14229 if group is None else _DTC_FORMAT_J2012_DA_04
    head = bytes([0x59, sub])

    def records(pairs) -> bytes:
        return b"".join(code.to_bytes(3, "big") + bytes([st]) for code, st in pairs)

    def severity(code: int) -> int:
        return specs[code].severity if code in specs else 0x41

    if sub in (0x01, 0x02):
        mask = pdu[2] & _AVAILABILITY_MASK
        matched = [(c, st) for c, st in state.dtcs if st & mask]
        if sub == 0x01:
            return head + bytes([_AVAILABILITY_MASK, fmt]) + len(matched).to_bytes(2, "big")
        return head + bytes([_AVAILABILITY_MASK]) + records(matched)
    if sub == 0x03:
        return head                         # no snapshot is ever stored
    if sub in (0x04, 0x06):
        code = int.from_bytes(pdu[2:5], "big")
        status = dict(state.dtcs).get(code)
        if status is None:
            return _nrc(0x19, 0x31)
        rec = pdu[5]
        numbers = specs[code].snapshots if sub == 0x04 and code in specs else (
            specs[code].extended if code in specs else frozenset())
        if rec != 0xFF and rec not in numbers:
            return _nrc(0x19, 0x31)
        out = head + code.to_bytes(3, "big") + bytes([status])    # nothing captured
        if sub == 0x06 and code in specs:
            # an aging_counter record is always stored: recNo + the counter (0)
            aging = sorted(specs[code].aging) if rec == 0xFF else [r for r in [rec] if r in specs[code].aging]
            out += b"".join(bytes([r, 0x00]) for r in aging)
        return out
    if sub == 0x05:
        rec = pdu[2]
        if rec != 0xFF and not any(rec in d.stored for d in specs.values()):
            return _nrc(0x19, 0x31)
        return head + bytes([rec])                  # supported, nothing stored
    if sub in (0x07, 0x08):
        sev_mask, st_mask = pdu[2], pdu[3] & _AVAILABILITY_MASK
        matched = [(c, st) for c, st in state.dtcs if st & st_mask and severity(c) & sev_mask]
        if sub == 0x07:
            return head + bytes([_AVAILABILITY_MASK, fmt]) + len(matched).to_bytes(2, "big")
        return head + bytes([_AVAILABILITY_MASK]) + b"".join(
            bytes([severity(c), _DTC_FUNCTIONAL_UNIT]) + records([(c, st)]) for c, st in matched)
    if sub == 0x09:
        code = int.from_bytes(pdu[2:5], "big")
        status = dict(state.dtcs).get(code)
        if status is None:
            return _nrc(0x19, 0x31)
        return head + bytes([_AVAILABILITY_MASK, severity(code), _DTC_FUNCTIONAL_UNIT]) + records([(code, status)])
    if sub == 0x0A:
        return head + bytes([_AVAILABILITY_MASK]) + records(state.dtcs)
    if sub in (0x0B, 0x0C, 0x0D, 0x0E):
        return head + bytes([_AVAILABILITY_MASK])   # no failure recorded
    if sub == 0x14:
        # signed fault detection counter 1..126 (ISO Table 317; EDS#451)
        return head + b"".join(c.to_bytes(3, "big") + bytes([n]) for c, _ in state.dtcs
                               for n in [state.fault_counters.get(c, 0)] if 1 <= n <= 126)
    if sub == 0x15:
        return head + bytes([_AVAILABILITY_MASK]) + records(
            [(c, st) for c, st in state.dtcs if c in state.permanent_dtcs])
    if sub == 0x16:
        rec = pdu[2]
        if rec > 0xEF or not any(rec in d.extended for d in specs.values()):
            return _nrc(0x19, 0x31)
        # supported; only an aging_counter record is stored (DTC, status, counter 0)
        return head + bytes([rec]) + b"".join(
            c.to_bytes(3, "big") + bytes([st, 0x00]) for c, st in state.dtcs
            if c in specs and rec in specs[c].aging)
    if sub == 0x1A:
        rec = pdu[2]
        if not 0x01 <= rec <= 0xFD:
            return _nrc(0x19, 0x31)
        having = [(c, st) for c, st in state.dtcs if c in specs and rec in specs[c].extended]
        return head + bytes([_AVAILABILITY_MASK]) + (bytes([rec]) + records(having) if having else b"")
    # 0x55 reportWWHOBDDTCWithPermanentStatus
    if pdu[2] != group:
        return _nrc(0x19, 0x31)
    return head + bytes([group, _AVAILABILITY_MASK, _DTC_FORMAT_J2012_DA_04]) + records(
        [(c, st) for c, st in state.dtcs if c in state.permanent_dtcs])


# ---------------------------------------------------------------------------
# 0x2A periodic messages
# ---------------------------------------------------------------------------

# transmissionMode -> interval in seconds: the stack's slow / medium / fast.
_PERIODIC_INTERVAL_S = {0x01: 1.0, 0x02: 0.1, 0x03: 0.01}


def periodic_due(state: EcuState, now: float | None = None) -> list[bytes]:
    """Periodic messages due at `now`, as ``[pDID, data...]`` (UUDT, no PCI).

    Send each on ``state.model.periodic_can_id``. A subscription that has
    fallen behind sends one message, not a burst, and keeps its period from now.
    """
    now = state.clock() if now is None else now
    out = []
    for pid, sub in sorted(state.periodic.items()):
        if now >= sub[1]:
            out.append(bytes([pid]) + state.dids.get(0xF200 | pid, b""))
            sub[1] = sub[1] + sub[0] if now - sub[1] < sub[0] else now + sub[0]
    return out


def periodic_wait(state: EcuState, limit: float) -> float:
    """Seconds until the next periodic message is due, at most `limit`."""
    if not state.periodic:
        return limit
    nxt = min(sub[1] for sub in state.periodic.values()) - state.clock()
    return max(0.001, min(limit, nxt))


async def _send_periodic(bus, state: EcuState) -> None:
    can_id = state.model.periodic_can_id if state.model is not None else None
    if can_id is None:
        return
    for frame in periodic_due(state):
        if len(frame) <= 8:         # a classic CAN frame; longer needs CAN FD
            await bus.send(can_id, frame)


# ---------------------------------------------------------------------------
# In-process serving loop (VirtualBus)
# ---------------------------------------------------------------------------

async def run_on_bus(bus, state_box: dict, stop: asyncio.Event,
                     tx_id: int, verbose: bool = False, *,
                     fc_block_size: int = 0, fc_st_min: int = 0) -> None:
    """Serve UDS requests on an already-open bus until `stop` is set.

    `state_box` is a one-slot dict {"state": EcuState()} so the caller can
    swap in a fresh EcuState between jobs (job-state isolation — the runner's
    --virtual mode relies on this; validation report Bug 10).

    `fc_block_size` / `fc_st_min` (keyword-only) let a caller — tests, or
    code driving the sim in-process — make this simulated ECU pace a
    multi-frame request the way a real ECU can: advertise a non-zero
    BlockSize/STmin in its Flow Control, and (when fc_block_size != 0) send
    a further Flow Control after every fc_block_size consecutive frames
    received, until the request is fully reassembled. Defaults (0, 0) leave
    the original single-FC, no-pacing behaviour byte-identical — this is the
    path every current free-tier user (and the SocketCAN `run()` path) hits.
    """
    while not stop.is_set():
        await _send_periodic(bus, state_box["state"])
        result = await bus.recv(timeout=periodic_wait(state_box["state"], 0.05))
        if result is None:
            continue
        _, frame = result
        pci = (frame[0] >> 4) & 0x0F
        if pci == 0x0:
            length = frame[0] & 0x0F
            pdu = bytes(frame[1:1 + length])
        elif pci == 0x1:
            expected_len = ((frame[0] & 0x0F) << 8) | frame[1]
            chunks = [bytes(frame[2:])]
            await bus.send(tx_id, _engine.flow_control_cts(fc_block_size, fc_st_min))
            cf_since_fc = 0
            while sum(len(c) for c in chunks) < expected_len:
                res = await bus.recv(timeout=0.5)
                if res is None:
                    break
                _, cf = res
                if (cf[0] >> 4) == 0x2:
                    chunks.append(bytes(cf[1:]))
                    cf_since_fc += 1
                    if (fc_block_size != 0 and cf_since_fc == fc_block_size
                            and sum(len(c) for c in chunks) < expected_len):
                        await bus.send(tx_id, _engine.flow_control_cts(fc_block_size, fc_st_min))
                        cf_since_fc = 0
            pdu = (b"".join(chunks))[:expected_len]
        else:
            continue
        resp = handle_request(pdu, state_box["state"], verbose)
        if resp is None:
            continue
        frames = _engine.encode(resp)
        if len(frames) == 1:
            await bus.send(tx_id, frames[0])
        else:
            await bus.send(tx_id, frames[0])
            await bus.recv(timeout=0.5)
            for cf in frames[1:]:
                await bus.send(tx_id, cf)


# ---------------------------------------------------------------------------
# Zero-install demo (the wedge): sim + tester in one process, no hardware
# ---------------------------------------------------------------------------

async def run_demo(verbose: bool = False) -> int:
    """Run a short UDS conversation against the in-process simulator."""
    from xaloqi.tester import UdsTester, Session
    from xaloqi.tester.transport.virtual import VirtualBus

    rx_id, tx_id = 0x7DF, 0x7E8  # ECU perspective
    tester_bus, ecu_bus = VirtualBus.pair("xaloqi-sim-demo")
    state_box = {"state": EcuState()}
    stop = asyncio.Event()
    task = asyncio.create_task(run_on_bus(ecu_bus, state_box, stop, tx_id, verbose))

    print("\nXaloqi TestLab — simulated ECU demo (no hardware, no CAN stack)")
    print("─" * 64)
    ok = True
    try:
        async with UdsTester(tester_bus, rx_id=tx_id, tx_id=rx_id,
                             keepalive=False, verbose=verbose) as ecu:
            vin = await ecu.read_did(0xF190)
            print(f"  read_did(0xF190)  VIN            → {vin.data.decode(errors='replace')}")
            await ecu.session(Session.EXTENDED)
            print("  session(extended)                → OK")
            await ecu.security_access(level=1)
            print("  security_access(level=1)         → unlocked (AES-CMAC)")
            part = await ecu.read_did(0xF187)
            print(f"  read_did(0xF187)  part number   → {part.data.decode(errors='replace').strip()}")
            dtcs = await ecu.read_dtcs()
            print(f"  read_dtc                         → {len(dtcs.dtcs)} DTC(s)")
    except Exception as exc:
        ok = False
        print(f"  FAILED: {type(exc).__name__}: {exc}")
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    print("─" * 64)
    if ok:
        print("  All exchanges OK. Next: run a full YAML campaign against this ECU")
        print("  with the example bundled in this install (no download needed):\n")
        for line in _demo_next_command():
            print(f"    {line}")
        print("\n  More campaigns and quickstart docs: https://github.com/Xaloqi/xaloqi-testlab-core#readme\n")
    return 0 if ok else 1


def _demo_next_command() -> list[str]:
    """The literal `testlab-run` invocation to print after a successful demo.

    Resolves the config + campaign shipped in `xaloqi.examples` (installed
    alongside this package — see that module's docstring) so the command is
    copy-pasteable and actually works for a pip-installed user with no repo
    checkout (O-11: the previous text pointed at `testlab-run --virtual`
    alone, which fails with "--config or --workspace is required").
    """
    from importlib.resources import files as _resource_files

    examples = _resource_files("xaloqi.examples")
    config = examples.joinpath("testlab_config.yaml")
    campaign = examples.joinpath("campaigns", "standalone_validation.yaml")
    return [
        f"testlab-run --config {config} \\",
        f"            --campaign {campaign} \\",
        "            --job basic_validation --virtual",
    ]


# ---------------------------------------------------------------------------
# Main loop (SocketCAN process — requires xaloqi-tester-pro)
# ---------------------------------------------------------------------------

async def run(interface: str, rx_id: int, tx_id: int, verbose: bool,
              model: "EcuModel | None" = None) -> None:
    log.info("ECU simulator starting on %s (rx=0x%X tx=0x%X)", interface, rx_id, tx_id)
    state = EcuState(model)

    socketcan_factory = _plugins.get_transport("socketcan")
    async with socketcan_factory(interface) as bus:
        log.info("CAN bus open. Waiting for requests...")
        while True:
            try:
                await _send_periodic(bus, state)
                result = await bus.recv(timeout=periodic_wait(state, 5.0))
                if result is None:
                    continue

                arb_id, frame = result
                if arb_id != rx_id:
                    continue

                pci_type = (frame[0] >> 4) & 0x0F

                # Receive full ISO-TP message
                if pci_type == 0x0:  # SF
                    length = frame[0] & 0x0F
                    pdu = bytes(frame[1: 1 + length])
                elif pci_type == 0x1:  # FF — multi-frame request
                    expected_len = ((frame[0] & 0x0F) << 8) | frame[1]
                    frames_rx = [bytes(frame[2:])]
                    expected_sn = 1
                    # Send FC CTS
                    await bus.send(tx_id, _engine.flow_control_cts())
                    # Collect CFs
                    while sum(len(f) for f in frames_rx) < expected_len:
                        res = await bus.recv(timeout=1.0)
                        if res is None:
                            break
                        _, cf = res
                        if (cf[0] >> 4) == 0x2:
                            frames_rx.append(bytes(cf[1:]))
                    raw = b"".join(frames_rx)
                    pdu = raw[:expected_len]
                else:
                    continue

                if verbose:
                    log.debug("REQ  %s", pdu.hex())

                resp = handle_request(pdu, state, verbose)

                if resp is None:
                    continue  # no response (suppress)

                if verbose:
                    log.debug("RESP %s", resp.hex())

                frames = _engine.encode(resp)
                if len(frames) == 1:
                    await bus.send(tx_id, frames[0])
                else:
                    await bus.send(tx_id, frames[0])  # FF
                    await bus.recv(timeout=1.0)        # wait for FC CTS from tester
                    for cf in frames[1:]:
                        await bus.send(tx_id, cf)

            except Exception as exc:
                log.error("Error in main loop: %s", exc, exc_info=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="xaloqi-sim",
        description="Xaloqi TestLab ECU simulator — try a UDS server with nothing but Python",
    )
    parser.add_argument("--demo", action="store_true",
                        help="Run an in-process UDS demo against the simulator "
                             "(no hardware, no CAN stack)")
    parser.add_argument("--interface", default=os.environ.get("ECU_INTERFACE", "vcan0"),
                        help="SocketCAN interface to serve on (requires "
                             "xaloqi-tester-pro; default: vcan0)")
    parser.add_argument("--config", default=None, metavar="diagnostics_config.yaml",
                        help="Build the simulated ECU's DIDs, routines and DTCs from an EDS "
                             "diagnostics_config.yaml (default: the built-in set)")
    parser.add_argument("--description", default=None, metavar="eds_description.json",
                        help="Build the simulated ECU from an eds_description.json instead, "
                             "including its service table")
    parser.add_argument("--rx-id", type=lambda x: int(x, 0),
                        default=int(os.environ.get("ECU_RX_ID", "0x7DF"), 0))
    parser.add_argument("--tx-id", type=lambda x: int(x, 0),
                        default=int(os.environ.get("ECU_TX_ID", "0x7E8"), 0))
    parser.add_argument("--verbose", action="store_true",
                        default=os.environ.get("ECU_VERBOSE") == "1")
    args = parser.parse_args()

    if args.demo:
        return asyncio.run(run_demo(args.verbose))

    try:
        if args.config and args.description:
            print("ERROR: give --config or --description, not both", file=sys.stderr)
            return 1
        model = (EcuModel.from_description(args.description) if args.description
                 else EcuModel.from_config(args.config) if args.config else None)
        asyncio.run(run(args.interface, args.rx_id, args.tx_id, args.verbose, model))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Most likely: no SocketCAN transport installed (core-only install)
        print(f"ERROR: {exc}", file=sys.stderr)
        print("\nHint: `xaloqi-sim --demo` runs a full in-process demo with no "
              "hardware and no extra install.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
