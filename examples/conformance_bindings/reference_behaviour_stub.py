#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
reference_behaviour_stub.py -- a small, independent UDS server written for
the behaviour suite's own tests (xaloqi.tester.conformance.behaviour). It
shares no code with any stack the suite is run against.

It implements the behaviours the checks test, as this package reads ISO
14229-1, and nothing more. Its one job is to prove that the checks pass a
server that behaves as they expect, and FAIL a server that deviates: each
name in ``DEVIATIONS`` switches one behaviour off, and
tests/test_conformance_behaviour.py runs every check against the deviation
it exists to catch.

Exposed as a message-oriented CanBus (one complete UDS PDU per send/recv),
so it plugs into ``UdsTester(interface=ReferenceBehaviourBus(...))`` with no
ISO-TP. The arbitration ID a request is sent on tells physical from
functional addressing.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Dict, Iterable, List, Optional, Tuple

from xaloqi.tester.transport.base import CanBus

PHYS_ID = 0x7E0
FUNC_ID = 0x7DF
RESP_ID = 0x7E8

DEFAULT, PROGRAMMING, EXTENDED = 0x01, 0x02, 0x03
SESSIONS = (DEFAULT, PROGRAMMING, EXTENDED)
P2_MS = 50
P2_STAR_MS = 300
S3_MS = 400
SERVED_DID = 0xF190
EXTENDED_ONLY_SID = 0x85      # ControlDTCSetting: served outside the default session only
SEC_LEVEL = 0x01
SEC_MAX_ATTEMPTS = 3
SEC_DELAY_MS = 300
PENDING_RID = 0xF0F0          # RoutineControl start answered with 0x78 first
PENDING_FIRST_MS = 10
PENDING_STEPS = 2
PENDING_STEP_MS = 150
AVAILABILITY_MASK = 0x7F
DTC_FORMAT = 0x01             # ISO 14229-1 DTC format
INITIAL_DTCS = {0xC00100: 0x09, 0xC00200: 0x24, 0xC00300: 0x00}

DEVIATIONS = frozenset({
    "dsc_short_response",       # 0x10 positive response without P2/P2*
    "dsc_no_session_change",    # 0x10 answers but stays in the default session
    "s3_never_expires",
    "s3_too_short",             # session ends at S3 / 2
    "tp_does_not_restart_s3",
    "length_before_sid",        # unsupported SID with extra bytes -> 0x13
    "length_before_session",    # too-short service in the wrong session -> 0x13
    "subfn_after_length",       # unsupported sub-function with a wrong length -> 0x13
    "no_min_length",            # 0x10 with no sub-function byte -> 0x12
    "dsc_extra_bytes_accepted", # 10 01 00 served as 10 01
    "spr_ignored",              # positive response sent despite the bit
    "spr_suppresses_nrc",       # negative response suppressed by the bit
    "reset_ignores_spr",
    "functional_nrcs_sent",
    "functional_ignored",       # no answer to functional requests at all
    "tp_any_subfunction",       # 3E xx answered positively for any xx
    "unlocked_seed_nonzero",    # requestSeed when unlocked sends a fresh seed
    "key_without_seed_is_0x35", # sendKey with no seed requested -> invalidKey
    "any_key_accepted",
    "no_lockout",
    "delay_answers_0x36",       # requestSeed during the delay -> 0x36, not 0x37
    "no_relock_on_session_change",
    "pending_first_late",       # first 0x78 after twice P2
    "pending_gap_too_long",     # a gap longer than P2*
    "dsc_wrong_timing",         # 0x10 reports twice the P2 it declares
    "count_mismatch",           # 19 01 count one more than 19 02 lists
    "mask_ignored",             # 19 02 lists every DTC whatever the mask
    "clear_keeps_status",       # 0x14 answers 54 and changes nothing
})

_SFNS = 0x12


class ReferenceBehaviourServer:
    def __init__(self, deviations: Iterable[str] = ()) -> None:
        self.deviations = frozenset(deviations)
        unknown = self.deviations - DEVIATIONS
        if unknown:
            raise ValueError(f"unknown deviation(s): {sorted(unknown)}")
        self.session = DEFAULT
        self._s3_deadline = 0.0
        self.resets = 0
        self.unlocked = 0
        self._seed: Optional[Tuple[int, bytes]] = None
        self._failed = 0
        self._delay_until = 0.0
        self.dtcs: Dict[int, int] = dict(INITIAL_DTCS)
        # (delay before it is sent, PDU) for answers after the first.
        self.later: List[Tuple[float, bytes]] = []

    def _dev(self, name: str) -> bool:
        return name in self.deviations

    # -- timers ------------------------------------------------------------

    def _s3_ms(self) -> float:
        return S3_MS / 2 if self._dev("s3_too_short") else S3_MS

    def _tick(self) -> None:
        if (self.session != DEFAULT and not self._dev("s3_never_expires")
                and time.monotonic() > self._s3_deadline):
            self.session = DEFAULT

    def _restart_s3(self) -> None:
        self._s3_deadline = time.monotonic() + self._s3_ms() / 1000.0

    # -- dispatch ----------------------------------------------------------

    def handle(self, req: bytes, *, functional: bool = False) -> Optional[bytes]:
        """One request in; the response PDU, or None for no response."""
        self._tick()
        if functional and self._dev("functional_ignored"):
            return None
        resp, suppress = self._dispatch(req)
        is_tp = len(req) >= 1 and req[0] == 0x3E
        if not (is_tp and self._dev("tp_does_not_restart_s3")):
            self._restart_s3()
        if resp is None:
            return None
        if resp[0] == 0x7F:
            if functional and resp[2] in (0x11, 0x12, 0x31, 0x7E, 0x7F) \
                    and not self._dev("functional_nrcs_sent"):
                return None
            if suppress and self._dev("spr_suppresses_nrc"):
                return None
            return resp
        if suppress and not self._dev("spr_ignored"):
            return None
        return resp

    def _dispatch(self, req: bytes) -> Tuple[Optional[bytes], bool]:
        if not req:
            return None, False
        sid = req[0]
        handler = {
            0x10: self._dsc, 0x11: self._reset, 0x22: self._rdbi,
            0x3E: self._tp, EXTENDED_ONLY_SID: self._dtc_setting,
            0x27: self._security, 0x31: self._routine, 0x14: self._clear, 0x19: self._read_dtc,
        }.get(sid)
        if handler is None:
            if len(req) > 1 and self._dev("length_before_sid"):
                return _nrc(sid, 0x13), False
            return _nrc(sid, 0x11), False
        return handler(req)

    def _subfn(self, req: bytes, supported) -> Tuple[Optional[int], Optional[bytes], bool]:
        """The §7.7.3 order: min length, then sub-function supported."""
        sid = req[0]
        if len(req) < 2:
            return None, _nrc(sid, _SFNS if self._dev("no_min_length") else 0x13), False
        sub = req[1] & 0x7F
        suppress = bool(req[1] & 0x80)
        if sub not in supported:
            if len(req) != 2 and self._dev("subfn_after_length"):
                return None, _nrc(sid, 0x13), suppress
            return None, _nrc(sid, _SFNS), suppress
        return sub, None, suppress

    def _dsc(self, req: bytes):
        sub, err, suppress = self._subfn(req, SESSIONS)
        if err is not None:
            return err, suppress
        if len(req) != 2 and not self._dev("dsc_extra_bytes_accepted"):
            return _nrc(0x10, 0x13), suppress
        if not self._dev("dsc_no_session_change"):
            self.session = sub
        if not self._dev("no_relock_on_session_change"):
            self.unlocked = 0
        self._seed = None
        if self._dev("dsc_short_response"):
            return bytes([0x50, sub]), suppress
        p2 = 2 * P2_MS if self._dev("dsc_wrong_timing") else P2_MS
        return bytes([0x50, sub]) + p2.to_bytes(2, "big") + (P2_STAR_MS // 10).to_bytes(2, "big"), suppress

    def _reset(self, req: bytes):
        sub, err, suppress = self._subfn(req, (0x01,))
        if err is not None:
            return err, suppress
        self.resets += 1
        self.session = DEFAULT
        if self._dev("reset_ignores_spr"):
            return bytes([0x51, sub]), False
        return bytes([0x51, sub]), suppress

    def _tp(self, req: bytes):
        supported = range(0x80) if self._dev("tp_any_subfunction") else (0x00,)
        sub, err, suppress = self._subfn(req, supported)
        if err is not None:
            return err, suppress
        if len(req) != 2:
            return _nrc(0x3E, 0x13), suppress
        return bytes([0x7E, sub]), suppress

    def _rdbi(self, req: bytes):
        if len(req) != 3:
            return _nrc(0x22, 0x13), False
        did = int.from_bytes(req[1:3], "big")
        if did == SERVED_DID:
            return bytes([0x62]) + req[1:3] + b"REFSTUB", False
        if did == 0xF187:   # the session probe: served outside default only
            if self.session == DEFAULT:
                return _nrc(0x22, 0x31), False
            return bytes([0x62, 0xF1, 0x87, self.session]), False
        return _nrc(0x22, 0x31), False

    def _dtc_setting(self, req: bytes):
        if self.session == DEFAULT:
            if self._dev("length_before_session") and len(req) < 2:
                return _nrc(EXTENDED_ONLY_SID, 0x13), False
            return _nrc(EXTENDED_ONLY_SID, 0x7F), False
        sub, err, suppress = self._subfn(req, (0x01, 0x02))
        if err is not None:
            return err, suppress
        return bytes([0xC5, sub]), suppress


    # -- SecurityAccess ------------------------------------------------------

    def _security(self, req: bytes):
        if self.session == DEFAULT:
            return _nrc(0x27, 0x7F), False
        sub, err, suppress = self._subfn(req, (SEC_LEVEL, SEC_LEVEL + 1))
        if err is not None:
            return err, suppress
        now = time.monotonic()
        if sub % 2 == 1:
            if now < self._delay_until:
                return _nrc(0x27, 0x36 if self._dev("delay_answers_0x36") else 0x37), False
            if self.unlocked == sub and not self._dev("unlocked_seed_nonzero"):
                return bytes([0x67, sub, 0, 0, 0, 0]), suppress
            seed = os.urandom(4)
            while seed == b"\0\0\0\0":
                seed = os.urandom(4)
            self._seed = (sub, seed)
            return bytes([0x67, sub]) + seed, suppress
        level = sub - 1
        if self._seed is None or self._seed[0] != level:
            return _nrc(0x27, 0x35 if self._dev("key_without_seed_is_0x35") else 0x24), False
        _, seed = self._seed
        self._seed = None
        if req[2:] == key(level, seed) or self._dev("any_key_accepted"):
            self.unlocked = level
            self._failed = 0
            return bytes([0x67, sub]), suppress
        if self._dev("no_lockout"):
            return _nrc(0x27, 0x35), False
        self._failed += 1
        if self._failed >= SEC_MAX_ATTEMPTS:
            self._failed = 0
            self._delay_until = now + SEC_DELAY_MS / 1000.0
            return _nrc(0x27, 0x36), False
        return _nrc(0x27, 0x35), False

    # -- RoutineControl: one routine answered with responsePending -----------

    def _routine(self, req: bytes):
        sub, err, suppress = self._subfn(req, (0x01,))
        if err is not None:
            return err, suppress
        if len(req) != 4 or int.from_bytes(req[2:4], "big") != PENDING_RID:
            return _nrc(0x31, 0x31), False
        if self.session == DEFAULT:
            return _nrc(0x31, 0x31), False
        step = PENDING_STEP_MS
        first = 2 * P2_MS + 20 if self._dev("pending_first_late") else PENDING_FIRST_MS
        gap = P2_STAR_MS + 100 if self._dev("pending_gap_too_long") else step
        self.later = [(first, _nrc(0x31, 0x78))]
        for _ in range(PENDING_STEPS - 1):
            self.later.append((gap, _nrc(0x31, 0x78)))
        self.later.append((step, bytes([0x71, 0x01]) + req[2:4]))
        return None, False

    # -- DTCs --------------------------------------------------------------

    def _clear(self, req: bytes):
        if len(req) != 4:
            return _nrc(0x14, 0x13), False
        if req[1:4] != b"\xff\xff\xff":
            return _nrc(0x14, 0x31), False
        if not self._dev("clear_keeps_status"):
            for code in self.dtcs:
                self.dtcs[code] = 0x50
        return b"\x54", False

    def _read_dtc(self, req: bytes):
        sub, err, suppress = self._subfn(req, (0x01, 0x02))
        if err is not None:
            return err, suppress
        if len(req) != 3:
            return _nrc(0x19, 0x13), suppress
        mask = req[2]
        records = [(c, st & AVAILABILITY_MASK) for c, st in sorted(self.dtcs.items())
                   if self._dev("mask_ignored") or (st & mask & AVAILABILITY_MASK)]
        if sub == 0x01:
            n = len(records) + (1 if self._dev("count_mismatch") else 0)
            return bytes([0x59, 0x01, AVAILABILITY_MASK, DTC_FORMAT]) + n.to_bytes(2, "big"), suppress
        body = b"".join(c.to_bytes(3, "big") + bytes([st]) for c, st in records)
        return bytes([0x59, 0x02, AVAILABILITY_MASK]) + body, suppress


def key(level: int, seed: bytes, **_params) -> bytes:
    """The stub's key function: every seed byte XOR 0xA5. The profile points
    at it as reference_behaviour_stub:key."""
    return bytes(b ^ 0xA5 for b in seed)


def _nrc(sid: int, nrc: int) -> bytes:
    return bytes([0x7F, sid, nrc])


class ReferenceBehaviourBus(CanBus):
    """ReferenceBehaviourServer as a message-oriented CanBus."""

    is_message_transport = True

    def __init__(self, server: ReferenceBehaviourServer) -> None:
        self.server = server
        self._queue: List[Tuple[float, bytes]] = []   # (when it is due, PDU)

    async def send(self, arbitration_id: int, data: bytes) -> None:
        if arbitration_id not in (PHYS_ID, FUNC_ID):
            return
        resp = self.server.handle(bytes(data), functional=(arbitration_id == FUNC_ID))
        t = time.monotonic()
        if resp is not None:
            self._queue.append((t, resp))
        for delay_ms, pdu in self.server.later:
            t += delay_ms / 1000.0
            self._queue.append((t, pdu))
        self.server.later = []

    async def recv(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            if self._queue and self._queue[0][0] <= now:
                return RESP_ID, self._queue.pop(0)[1]
            if now >= deadline:
                return None
            due = self._queue[0][0] if self._queue else deadline
            await asyncio.sleep(max(0.0, min(due, deadline) - now))

    async def close(self) -> None:
        pass


# The profile this stub answers to, as a YAML-equivalent dict.
PROFILE = {
    "profile_version": 1,
    "stack": "reference behaviour stub",
    "sample": "examples/conformance_bindings/reference_behaviour_stub.py",
    "tested": "this repository",
    "addressing": {"physical_request_id": PHYS_ID, "response_id": RESP_ID,
                   "functional_request_id": FUNC_ID},
    "sessions": {
        "default": DEFAULT,
        "non_default": [EXTENDED, PROGRAMMING],
        "s3_ms": S3_MS,
        "default_refused_sid": EXTENDED_ONLY_SID,
        "probe": {"request": "22 F1 87", "in_default": "7F 22 31", "in_non_default": "62 F1 87"},
    },
    "timing": {"p2_ms": P2_MS, "p2_star_ms": P2_STAR_MS},
    "absent": {"sid": 0x83, "did": 0x1234},
    "did": {"id": SERVED_DID},
    "reset": {"sub_function": 0x01, "recovery_ms": 50},
    "security": {"level": SEC_LEVEL, "session": EXTENDED, "key_function": "reference_behaviour_stub:key",
                 "max_attempts": SEC_MAX_ATTEMPTS, "delay_ms": SEC_DELAY_MS},
    "pending": {"request": "31 01 F0 F0", "final_response": "71 01 F0 F0", "session": EXTENDED},
    "dtcs": {"codes": list(INITIAL_DTCS), "availability_mask": AVAILABILITY_MASK},
    "silence_ms": 150,
    "response_timeout_ms": 300,
}
