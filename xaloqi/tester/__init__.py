# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
xaloqi/tester/__init__.py — Public API for xaloqi-tester.

Usage:
    async with UdsTester("vcan0", rx_id=0x7E8, tx_id=0x7DF) as ecu:
        await ecu.session(Session.EXTENDED)
        vin = await ecu.read_did(0xF190)

Pro features (real transports, SOVD, multi-ECU workspaces) are provided by
the separately-installed ``xaloqi-tester-pro`` package and re-exported here
for API compatibility: ``from xaloqi.tester import DoipBus`` keeps working
when pro is installed, and raises with an informative message when it is not
(see __getattr__ at the end of this module).
"""
from __future__ import annotations

import asyncio
import collections
import enum
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Awaitable, Callable, Dict, List, Optional, Tuple, Union
)

from .exceptions import (
    UdsError, NrcError, TimeoutError, TransportError, ConfigError, LicenseError,
    SovdError, FlowControlOverflowError, ResponsePendingTimeoutError,
    RoutingActivationRefused,
)
from ._isotp import IsoTpEngine, decode_st_min, _WFT_MAX, _N_BS_TIMEOUT
from ._security import derive_key
from ._config import TesterConfig, load_config, load_eds_config, load_testlab_config
from .transport.base import CanBus
from .transport.virtual import VirtualBus
from . import _plugins

__all__ = [
    # Main classes
    "UdsTester", "SyncUdsTester",
    # Workspace (pro, lazy re-export)
    "UdsWorkspace", "SyncUdsWorkspace",
    # Enumerations
    "Session", "ResetType", "RoutineControl", "DtcStatusMask", "CommControlType",
    "PeriodicRate",
    # Response types
    "UdsResponse", "ResponsePending", "DidResponse", "MemoryResponse", "DtcRecord", "DtcResponse",
    "FaultDetectionCounterRecord", "FaultDetectionCounterResponse",
    "DtcSnapshotIdentification", "DtcSnapshotIdResponse", "DtcDataRecord", "DtcDataResponse",
    "DtcStoredDataEntry", "DtcStoredDataResponse",
    "DtcExtDataByRecordEntry", "DtcExtDataByRecordResponse", "IoControlResponse",
    "SecuritySeedResponse", "AuthChallengeResponse", "RoutineResponse",
    "PeriodicFrame", "PeriodicResponse",
    # Exceptions
    "UdsError", "NrcError", "TimeoutError", "TransportError", "ConfigError", "LicenseError",
    "SovdError", "FlowControlOverflowError", "ResponsePendingTimeoutError",
    "RoutingActivationRefused",
    # SOVD (pro, lazy re-export)
    "SovdTester",
    # Config
    "TesterConfig", "load_config", "load_eds_config", "load_testlab_config",
    # Transport (paid ones are pro, lazy re-export)
    "CanBus", "VirtualBus", "SocketCanBus", "HardwareBus", "PcanBus", "KvaserBus",
    "DoipBus",
]

# v1.4.x API names that now live in xaloqi-tester-pro. Resolved lazily via
# module __getattr__ so `from xaloqi.tester import DoipBus` keeps working in
# a core+pro install without core importing pro at load time.
_PRO_EXPORTS = {
    "SovdTester":       "sovd_tester:SovdTester",
    "UdsWorkspace":     "workspace:UdsWorkspace",
    "SyncUdsWorkspace": "workspace:SyncUdsWorkspace",
    "SocketCanBus":     "transport.socketcan:SocketCanBus",
    "HardwareBus":      "transport.hardware:HardwareBus",
    "PcanBus":          "transport.hardware:PcanBus",
    "KvaserBus":        "transport.hardware:KvaserBus",
    "DoipBus":          "transport.doip:DoipBus",
}


def __getattr__(name: str):
    target = _PRO_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'xaloqi.tester' has no attribute '{name}'")
    mod_path, _, attr = target.partition(":")
    try:
        import importlib
        mod = importlib.import_module(f"xaloqi_tester_pro.{mod_path}")
    except ImportError as exc:
        raise ImportError(
            f"'{name}' is part of Xaloqi TestLab Pro — {_plugins.PRO_URL}\n"
            f"Install the xaloqi-tester-pro wheel from your TestLab ZIP to enable it."
        ) from exc
    return getattr(mod, attr)


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class Session(enum.IntEnum):
    DEFAULT     = 0x01
    PROGRAMMING = 0x02
    EXTENDED    = 0x03


class ResetType(enum.IntEnum):
    HARD    = 0x01
    KEY_OFF = 0x02
    SOFT    = 0x03


class PeriodicRate(enum.IntEnum):
    """0x2A transmissionMode (ISO 14229-1 Annex C.4). The ECU sets the interval
    of each rate; the EDS defaults are 1000 / 100 / 10 ms."""
    SLOW   = 0x01
    MEDIUM = 0x02
    FAST   = 0x03


class RoutineControl(enum.IntEnum):
    START          = 0x01
    STOP           = 0x02
    REQUEST_RESULT = 0x03


class DtcStatusMask(enum.IntFlag):
    TEST_FAILED                    = 0x01
    TEST_FAILED_THIS_CYCLE         = 0x02
    PENDING_DTC                    = 0x04
    CONFIRMED_DTC                  = 0x08
    TEST_NOT_COMPLETED_SINCE_CLEAR = 0x10
    TEST_FAILED_SINCE_CLEAR        = 0x20
    TEST_NOT_COMPLETED_THIS_CYCLE  = 0x40
    WARNING_INDICATOR_REQUESTED    = 0x80
    ALL                            = 0xFF


def _max_block_data_len(resp: bytes) -> Optional[int]:
    """Data bytes per 0x36 block from a 0x34 positive answer, or None.

    [0x74, lengthFormatIdentifier, maxNumberOfBlockLength...]: the high nibble
    of lengthFormatIdentifier is the length's byte count (ISO 14229-1).
    """
    if len(resp) < 3 or resp[0] != 0x74:
        return None
    n = resp[1] >> 4
    if n == 0 or len(resp) < 2 + n:
        return None
    max_len = int.from_bytes(resp[2:2 + n], "big")
    return max_len - 2 if max_len > 2 else None


class CommControlType(enum.IntEnum):
    ENABLE_RX_TX          = 0x00
    ENABLE_RX_DISABLE_TX  = 0x01
    DISABLE_RX_ENABLE_TX  = 0x02
    DISABLE_RX_TX         = 0x03


# ---------------------------------------------------------------------------
# Response types
# ---------------------------------------------------------------------------

# NRC 0x78 requestCorrectlyReceived-ResponsePending (ISO 14229-1).
_NRC_RESPONSE_PENDING = 0x78

# ΔP2 added to the ECU's P2*server_max to get P2*client (ISO 14229-2).
_P2_STAR_MARGIN_MS = 500


@dataclass(frozen=True)
class ResponsePending:
    """
    The responsePending (NRC 0x78) phase of one exchange.

    count:    how many ``7F <SID> 78`` frames preceded the final response.
    gaps_ms:  empty when count is 0. Otherwise count + 1 intervals: request
              sent -> first 0x78, each 0x78 -> the next, last 0x78 -> final
              response. Each interval after the first must stay under the
              ECU's P2*server_max.
    """
    count: int = 0
    gaps_ms: Tuple[float, ...] = ()


@dataclass
class UdsResponse:
    """Base response. All service responses inherit from this.

    latency_ms runs from the request to the final response, so it includes
    any responsePending phase; ``pending`` describes that phase.
    """
    raw: bytes
    latency_ms: float
    pending: ResponsePending = field(default_factory=ResponsePending, kw_only=True)


@dataclass
class DidResponse(UdsResponse):
    did_id: int
    data: bytes

    def as_int(self, signed: bool = False) -> int:
        """Interpret data as big-endian integer."""
        return int.from_bytes(self.data, "big", signed=signed)

    def as_int8_offset(self, offset: int = 0) -> int:
        """Single byte decoded as T = raw - offset. Used for temp DIDs."""
        return self.data[0] - offset

    def as_uint16_be(self) -> int:
        """Two bytes, big-endian unsigned."""
        return int.from_bytes(self.data[:2], "big")

    def as_float_scaled(self, scale: float, offset: float = 0.0) -> float:
        """Linear scaling: value = raw * scale + offset."""
        return self.as_int() * scale + offset


@dataclass
class MemoryResponse(UdsResponse):
    """Response to 0x23 ReadMemoryByAddress."""
    address: int
    data: bytes

    def as_int(self, signed: bool = False) -> int:
        """Interpret data as big-endian integer."""
        return int.from_bytes(self.data, "big", signed=signed)


@dataclass
class DtcRecord:
    code: int
    status_mask: int
    description: str


@dataclass
class DtcResponse(UdsResponse):
    dtcs: List[DtcRecord] = field(default_factory=list)


@dataclass
class FaultDetectionCounterRecord:
    code: int
    counter: int


@dataclass
class FaultDetectionCounterResponse(UdsResponse):
    records: List[FaultDetectionCounterRecord] = field(default_factory=list)


@dataclass
class DtcSnapshotIdentification:
    """One entry of 0x19 0x03: a DTC and one of its stored snapshot records."""
    code: int
    record_number: int


@dataclass
class DtcSnapshotIdResponse(UdsResponse):
    """0x19 0x03 reportDTCSnapshotIdentification [Xaloqi/EDS#388]."""
    records: List[DtcSnapshotIdentification] = field(default_factory=list)


@dataclass
class DtcDataRecord:
    """One snapshot (0x04) or extended-data (0x06) record of a DTC.

    ``data`` is the record's bytes after its record number (for a snapshot,
    after numberOfIdentifiers too: the {DID, data} pairs). ``dids`` maps each
    DID to its data when the DID lengths were known, else None.
    """
    record_number: int
    data: bytes
    dids: Optional[Dict[int, bytes]] = None


@dataclass
class DtcDataResponse(UdsResponse):
    """0x19 0x04 / 0x06: the DTC, its status and its stored records.

    ``payload`` is everything after DTCAndStatusRecord (empty: no record
    stored). ``records`` is the payload split per record; it stops at the
    first record whose length is not known and keeps the rest in ``payload``
    only (``complete`` is then False).
    """
    code: int = 0
    status_mask: int = 0
    payload: bytes = b""
    records: List[DtcDataRecord] = field(default_factory=list)
    complete: bool = True


@dataclass
class DtcExtDataByRecordEntry:
    """One DTC of 0x19 0x16: its status and the record's data."""
    code: int
    status_mask: int
    data: bytes


@dataclass
class DtcExtDataByRecordResponse(UdsResponse):
    """0x19 0x16 reportDTCExtDataRecordByRecordNumber [Xaloqi/EDS#145].

    ``entries`` needs the record length; without it only ``payload`` (after
    the echoed record number) is set and ``complete`` is False.
    """
    record_number: int = 0
    payload: bytes = b""
    entries: List[DtcExtDataByRecordEntry] = field(default_factory=list)
    complete: bool = True


@dataclass(frozen=True)
class PeriodicFrame:
    """One 0x2A periodic message: [periodicDataIdentifier, data...] on its own CAN ID."""
    t: float        # seconds after the positive response to the 0x2A request
    pid: int        # periodicDataIdentifier, the low byte of 0xF2xx
    data: bytes


@dataclass
class PeriodicResponse(UdsResponse):
    """A started, collected and stopped 0x2A subscription (see read_periodic).

    ``raw`` is the positive response to the start request. ``frames`` are the
    periodic messages received in the window, in arrival order.
    """
    frames: List[PeriodicFrame]
    window_s: float
    rate: int
    pids: Tuple[int, ...]
    periodic_can_id: int

    @property
    def count(self) -> int:
        return len(self.frames)

    def frames_for(self, pid: int) -> List[PeriodicFrame]:
        return [f for f in self.frames if f.pid == pid]

    def intervals_ms(self, pid: Optional[int] = None) -> List[float]:
        """Gaps between consecutive messages, per pDID (all of them if None
        and only one was subscribed)."""
        if pid is None:
            if len(self.pids) != 1:
                raise ValueError("several periodic DIDs: give pid")
            pid = self.pids[0]
        fs = self.frames_for(pid)
        return [(b.t - a.t) * 1000.0 for a, b in zip(fs, fs[1:])]


@dataclass
class IoControlResponse(UdsResponse):
    """0x2F InputOutputControlByIdentifier positive response."""
    did: int = 0
    param: int = 0
    control_state: bytes = b""


@dataclass
class SecuritySeedResponse(UdsResponse):
    level: int
    seed: bytes


@dataclass
class AuthChallengeResponse(UdsResponse):
    """0x29 verifyCertificateUnidirectional positive response (69 01)."""
    return_value: int
    challenge: bytes


@dataclass
class RoutineResponse(UdsResponse):
    routine_id: int
    control_type: int
    status_record: bytes


# ---------------------------------------------------------------------------
# NRC name table
# ---------------------------------------------------------------------------

_NRC_NAMES = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLength",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x34: "authenticationRequired",
    0x35: "invalidKey",
    0x36: "exceededNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x51: "certificateVerificationFailedInvalidSignature",
    0x52: "certificateVerificationFailedInvalidChainOfTrust",
    0x54: "certificateVerificationFailedInvalidFormat",
    0x55: "certificateVerificationFailedInvalidContent",
    0x58: "ownershipVerificationFailed",
    0x59: "challengeCalculationFailed",
    0x5C: "configurationDataUsageFailed",
    0x70: "uploadDownloadNotAccepted",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
}


# ---------------------------------------------------------------------------
# UdsTester
# ---------------------------------------------------------------------------


def _parse_dtc_records(resp: bytes, tester: "UdsTester", snapshot: bool,
                       lengths: Dict[int, int], single: bool) -> DtcDataResponse:
    """Split a 0x19 0x04 / 0x06 response into records (see DtcDataResponse)."""
    code = int.from_bytes(resp[2:5], "big") if len(resp) >= 5 else 0
    status = resp[5] if len(resp) >= 6 else 0
    payload = bytes(resp[6:])
    records: List[DtcDataRecord] = []
    complete = True
    i = 0
    while i < len(payload):
        rec = payload[i]
        if snapshot:
            if i + 2 > len(payload):
                complete = False
                break
            n_ids = payload[i + 1]
            j = i + 2
            dids: Dict[int, bytes] = {}
            known = True
            for _ in range(n_ids):
                if j + 2 > len(payload):
                    known = False
                    break
                did = int.from_bytes(payload[j:j + 2], "big")
                if did not in lengths:
                    known = False
                    break
                dids[did] = payload[j + 2:j + 2 + lengths[did]]
                j += 2 + lengths[did]
            if not known:
                if single and not records:
                    records.append(DtcDataRecord(rec, payload[i + 1:], None))
                    i = len(payload)
                    break
                complete = False
                break
            records.append(DtcDataRecord(rec, payload[i + 1:j], dids))
            i = j
        else:
            if rec in lengths:
                n = lengths[rec]
            elif single and not records:
                n = len(payload) - i - 1
            else:
                complete = False
                break
            records.append(DtcDataRecord(rec, payload[i + 1:i + 1 + n]))
            i += 1 + n
    return DtcDataResponse(raw=resp, latency_ms=tester._last_latency_ms,
                           pending=tester._last_pending, code=code, status_mask=status,
                           payload=payload, records=records, complete=complete)


@dataclass
class DtcStoredDataEntry:
    """One entry of 0x19 0x05: a stored-data record of one DTC.

    ``dids`` maps each DID to its data; ``data`` is the bytes after
    numberOfIdentifiers (the {DID, data} pairs).
    """
    record_number: int
    code: int
    status_mask: int
    data: bytes
    dids: Dict[int, bytes] = field(default_factory=dict)


@dataclass
class DtcStoredDataResponse(UdsResponse):
    """0x19 0x05 reportDTCStoredDataByRecordNumber [Xaloqi/EDS#734].

    ``record_number`` is the number the ECU echoed or asked for (0xFF: all).
    ``payload`` is everything after ``59 05`` (empty: no record stored, the
    ECU answered the number alone). ``entries`` is the payload split per
    (record, DTC); it stops at the first DID whose length is not known and
    ``complete`` is then False (the payload is kept).
    """
    record_number: int = 0
    payload: bytes = b""
    entries: List[DtcStoredDataEntry] = field(default_factory=list)
    complete: bool = True


def _parse_dtc_stored_data(resp: bytes, tester: "UdsTester", requested: int,
                           lengths: Dict[int, int]) -> DtcStoredDataResponse:
    """Split a 0x19 0x05 response into entries (see DtcStoredDataResponse)."""
    body = bytes(resp[2:])
    entries: List[DtcStoredDataEntry] = []
    complete = True
    if len(body) == 1:                          # §11.3.1.5: nothing stored, the number alone
        if body[0] != requested:
            raise TransportError(
                f"ReadDTCStoredData response: asked for record 0x{requested:02X}, "
                f"ECU answered 0x{body[0]:02X}")
        body = b""
    i = 0
    while i < len(body):
        if i + 6 > len(body):
            complete = False
            break
        n_ids = body[i + 5]
        j = i + 6
        dids: Dict[int, bytes] = {}
        known = True
        for _ in range(n_ids):
            if j + 2 > len(body):
                known = False
                break
            did = int.from_bytes(body[j:j + 2], "big")
            n = lengths.get(did)
            if n is None or j + 2 + n > len(body):
                known = False
                break
            dids[did] = body[j + 2:j + 2 + n]
            j += 2 + n
        if not known:
            complete = False
            break
        entries.append(DtcStoredDataEntry(
            record_number=body[i], code=int.from_bytes(body[i + 1:i + 4], "big"),
            status_mask=body[i + 4], data=body[i + 6:j], dids=dids))
        i = j
    return DtcStoredDataResponse(
        raw=resp, latency_ms=tester._last_latency_ms, pending=tester._last_pending,
        record_number=requested, payload=body, entries=entries, complete=complete)


# Services whose positive response echoes the request's sub-function byte
# (suppressPosRspMsgIndicationBit, bit 7, masked).
_SUBFUNCTION_SIDS = frozenset({
    0x10, 0x11, 0x19, 0x27, 0x28, 0x29, 0x2C, 0x31, 0x3E,
    0x83, 0x85, 0x86, 0x87,
})
_UNSOLICITED_MAX = 1024


class UdsTester:
    """
    Async UDS tester. Use as an async context manager.

    Args:
        interface:  CAN interface name for SocketCAN (e.g. "vcan0", "can0")
                    OR a CanBus instance for testing with VirtualBus.
        rx_id:      CAN ID to receive responses from (ECU TX ID).
        tx_id:      CAN ID to send requests to (ECU RX ID / functional address).
        timeout:    Default response timeout in seconds. Default: 0.15 (150ms).
        keepalive:  If True, send TesterPresent every 2s in background.
        p2_timeout: ISO-TP P2 server max timeout override. Default: 0.15s.
        verbose:    If True, log every CAN frame to stderr.
        p2_star_timeout: P2*client in seconds: how long to wait for the next
                    frame after an NRC 0x78 (responsePending). Default 5.5 s,
                    the ISO 14229-2 default P2*server_max of 5000 ms plus a
                    500 ms margin.
        max_pending: Cap in seconds on one request's whole exchange once the
                    ECU has answered 0x78. Past it, ResponsePendingTimeoutError.
                    Default 120 s.
        fc_id:      CAN ID for the flow-control frames the tester sends while it
                    receives a multi-frame answer. Default: tx_id. Set it to the
                    ECU's physical request ID when tx_id is a functional ID: ISO
                    15765-2 allows flow control only on the physical channel.
    """

    def __init__(
        self,
        interface: Union[str, CanBus],
        rx_id: int,
        tx_id: int,
        timeout: float = 0.15,
        keepalive: bool = True,
        p2_timeout: float = 0.15,
        verbose: bool = False,
        p2_star_timeout: float = 5.5,
        max_pending: float = 120.0,
        fc_id: Optional[int] = None,
    ) -> None:
        if p2_star_timeout <= 0:
            raise ValueError(f"p2_star_timeout must be > 0, got {p2_star_timeout}")
        if max_pending <= 0:
            raise ValueError(f"max_pending must be > 0, got {max_pending}")
        self._interface = interface
        self._rx_id = rx_id
        self._tx_id = tx_id
        self._fc_id = tx_id if fc_id is None else fc_id
        self._timeout = timeout
        self._keepalive = keepalive
        self._p2_timeout = p2_timeout
        self._verbose = verbose
        self._p2_star_timeout = p2_star_timeout
        self._max_pending = max_pending

        self._bus: Optional[CanBus] = None
        self._isotp = IsoTpEngine()
        self._keepalive_task: Optional[asyncio.Task] = None
        # Serialises everything that writes to the bus. Before ISO-TP flow
        # control, a multi-frame TX completed in one uninterrupted burst, so
        # the background keepalive could never land between frames. Now that
        # STmin/BlockSize make a transfer yield for seconds at a time, an
        # unsynchronised TesterPresent Single Frame on the same tx_id would
        # arrive mid-reassembly and abort the ECU's in-progress message —
        # precisely during the long transfers (TransferData) this fix targets.
        self._request_lock = asyncio.Lock()
        self._last_latency_ms: float = 0.0
        self._last_pending: ResponsePending = ResponsePending()
        # PDUs on rx_id that were not the answer to the request in flight
        # (late answers, events). Bounded so an ECU that streams events cannot
        # grow it without limit; the oldest entry goes first.
        self._unsolicited: "collections.deque[bytes]" = collections.deque(
            maxlen=_UNSOLICITED_MAX)

        # DID config for multi-DID parsing (populated by from_config)
        self._did_defs: Dict[int, "DidDef"] = {}  # type: ignore[name-defined]

    @classmethod
    def from_config(
        cls,
        config_path: Union[str, Path],
        **kwargs,
    ) -> "UdsTester":
        """
        Create UdsTester pre-configured from diagnostics_config.yaml or testlab_config.yaml.
        """
        config = load_config(config_path)
        tester = cls(
            interface=kwargs.pop("interface", config.interface),
            rx_id=kwargs.pop("rx_id", config.rx_id),
            tx_id=kwargs.pop("tx_id", config.tx_id),
            p2_timeout=kwargs.pop("p2_timeout", config.p2_timeout_ms / 1000.0),
            p2_star_timeout=kwargs.pop(
                "p2_star_timeout",
                (config.p2_star_timeout_ms + _P2_STAR_MARGIN_MS) / 1000.0,
            ),
            **kwargs,
        )
        # Store DID definitions for multi-DID parsing
        from ._config import DidDef
        tester._did_defs = {d.id: d for d in config.dids}
        return tester

    @classmethod
    def sync(
        cls,
        interface: Union[str, CanBus],
        rx_id: int,
        tx_id: int,
        **kwargs,
    ) -> "SyncUdsTester":
        """Return a synchronous facade. Use as a regular context manager (not async)."""
        async_tester = cls(interface, rx_id, tx_id, **kwargs)
        return SyncUdsTester(async_tester)

    # ── Context manager ──────────────────────────────────────────────────────

    async def __aenter__(self) -> "UdsTester":
        # Open bus. A string interface means SocketCAN — provided by
        # xaloqi-tester-pro via the transport registry. There is no runtime
        # license gate in core: the free tier (VirtualBus instances) simply
        # has nothing to gate; pro transports enforce licensing themselves.
        if isinstance(self._interface, str):
            factory = _plugins.get_transport("socketcan")
            bus = factory(self._interface)
            if hasattr(bus, "_open"):
                await bus._open()
            elif hasattr(bus, "open") and callable(bus.open):
                await bus.open()
            self._bus = bus
        else:
            self._bus = self._interface
            # Call open() if the bus has it (e.g. DoipBus needs TCP connect + routing activation)
            if hasattr(self._bus, "open") and callable(self._bus.open):
                await self._bus.open()

        # Start keepalive
        if self._keepalive:
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

        return self

    async def __aexit__(self, *args) -> None:
        # Cancel keepalive
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
            self._keepalive_task = None

        # Close bus (only if we opened it)
        if self._bus is not None and isinstance(self._interface, str):
            await self._bus.close()
            self._bus = None

    # ── Internal request/response ────────────────────────────────────────────

    def _log(self, direction: str, can_id: int, data: bytes) -> None:
        if self._verbose:
            hex_data = " ".join(f"{b:02X}" for b in data)
            import sys
            print(f"  {direction} [{can_id:03X}] {hex_data}", file=sys.stderr)

    async def _request(self, pdu: bytes, timeout: Optional[float] = None) -> bytes:
        """
        Serialising wrapper around the request/response exchange.

        Holds ``_request_lock`` for the whole exchange so the background
        keepalive task (and any concurrent caller) cannot interleave a frame
        into an in-progress multi-frame sequence.
        """
        async with self._request_lock:
            return await self._request_locked(pdu, timeout)

    async def _request_locked(self, pdu: bytes, timeout: Optional[float] = None) -> bytes:
        """
        Core request/response method. All service methods call this via
        :meth:`_request`, which holds the bus lock.

        1. Encode pdu via IsoTpEngine
        2. Send CAN frames (handling multi-frame FC handshake)
        3. Receive response frames (handling multi-frame assembly)
        4. Decode response via IsoTpEngine
        5. On 7F <SID> 78 (responsePending): wait up to P2*client for the
           next frame and repeat, at most max_pending in total
        6. If response[0] == 0x7F: raise NrcError
        7. Return response bytes (positive response)
        """
        if self._bus is None:
            raise TransportError("UdsTester not open — use 'async with UdsTester(...) as ecu'")

        t_start = time.monotonic()
        effective_timeout = timeout if timeout is not None else self._timeout
        self._last_pending = ResponsePending()

        # Message-oriented transports (DoIP) carry whole UDS PDUs — no ISO-TP.
        if getattr(self._bus, "is_message_transport", False):
            sid = pdu[0]
            self._log("TX", self._tx_id, pdu)
            await self._bus.send(self._tx_id, pdu)
            return await self._await_final_response(
                pdu, effective_timeout, t_start, self._recv_message_pdu)

        # TX. encode() validates the payload first, so an empty PDU still
        # raises TransportError here rather than an IndexError on pdu[0].
        frames = self._isotp.encode(pdu)
        sid = pdu[0]
        if len(frames) == 1:
            self._log("TX", self._tx_id, frames[0])
            await self._bus.send(self._tx_id, frames[0])
        else:
            # Multi-frame TX: send FF, wait for FC, send CFs — honouring the
            # ECU's BlockSize/STmin/WAIT/OVERFLOW (ISO 15765-2 §9.6, O-13).
            self._log("TX-FF", self._tx_id, frames[0])
            await self._bus.send(self._tx_id, frames[0])

            bs, st_raw = await self._await_flow_control(sid, _N_BS_TIMEOUT)
            st = decode_st_min(st_raw)
            sent_in_block = 0
            for i, cf in enumerate(frames[1:]):
                # STmin is strictly the minimum gap between two CONSECUTIVE
                # CFs (ISO 15765-2 §9.6.5.5). Applying it before the first CF
                # of a block too (i.e. right after the FC) is a superset of
                # that requirement — it can never violate the spec, and is
                # safer against real ECUs that are picky about the FF->CF1
                # gap as well. With BS=0/STmin=0 (VirtualBus / xaloqi-sim
                # --demo default) `st` is 0 and `bs` is 0, so neither branch
                # below fires and the frame sequence is byte-for-byte
                # identical to the pre-O-13 behaviour.
                if st > 0:
                    await asyncio.sleep(st)
                self._log("TX-CF", self._tx_id, cf)
                await self._bus.send(self._tx_id, cf)
                sent_in_block += 1
                is_last = (i == len(frames) - 2)
                if bs != 0 and sent_in_block == bs and not is_last:
                    bs, st_raw = await self._await_flow_control(sid, _N_BS_TIMEOUT)
                    st = decode_st_min(st_raw)
                    sent_in_block = 0

        return await self._await_final_response(
            pdu, effective_timeout, t_start, self._recv_isotp_pdu)

    async def _await_final_response(
        self,
        pdu: bytes,
        timeout: float,
        t_start: float,
        recv_pdu: Callable[[int, float, float], Awaitable[bytes]],
    ) -> bytes:
        """
        Receive response PDUs until one is final, absorbing responsePending.

        ``7F <sid> 78`` is an interim answer (ISO 14229-1; P2*client per
        ISO 14229-2): the next frame is awaited for up to p2_star_timeout,
        and the whole exchange is capped at max_pending. A 0x78 naming a
        different SID is not an answer to this request; it is skipped and
        the current deadline still applies. Records the phase in
        ``self._last_pending``.

        A PDU is the answer only if it is ``7F <sid> <nrc>``, or a positive
        response ``sid + 0x40`` that also echoes the request's sub-function
        where the service has one. Anything else (a late answer to an earlier
        request, an event on the same ID) goes to the unsolicited queue and
        is read with :meth:`wait_unsolicited` (TestLab#175).
        """
        sid = pdu[0]
        sub = (pdu[1] & 0x7F) if (sid in _SUBFUNCTION_SIDS and len(pdu) > 1) else None
        pending_count = 0
        gaps_ms: List[float] = []
        t_prev = t_start
        cap_deadline = t_start + self._max_pending
        frame_timeout = timeout
        deadline = time.monotonic() + timeout

        while True:
            try:
                response = await recv_pdu(sid, deadline, frame_timeout)
            except TimeoutError:
                if pending_count and deadline >= cap_deadline:
                    raise ResponsePendingTimeoutError(
                        sid=sid, pending_count=pending_count,
                        elapsed=time.monotonic() - t_start,
                        cap=self._max_pending,
                    ) from None
                raise
            now = time.monotonic()

            if (len(response) >= 3 and response[0] == 0x7F
                    and response[2] == _NRC_RESPONSE_PENDING):
                if response[1] != sid:
                    continue
                pending_count += 1
                gaps_ms.append((now - t_prev) * 1000.0)
                t_prev = now
                if now >= cap_deadline:
                    raise ResponsePendingTimeoutError(
                        sid=sid, pending_count=pending_count,
                        elapsed=now - t_start, cap=self._max_pending,
                    )
                frame_timeout = self._p2_star_timeout
                deadline = min(now + frame_timeout, cap_deadline)
                continue

            if not self._is_answer(response, sid, sub):
                self._unsolicited.append(bytes(response))
                continue

            if pending_count:
                gaps_ms.append((now - t_prev) * 1000.0)
            self._last_pending = ResponsePending(pending_count, tuple(gaps_ms))
            self._last_latency_ms = (now - t_start) * 1000.0
            return self._check_nrc(response, sid)

    @staticmethod
    def _is_answer(response: bytes, sid: int, sub: Optional[int]) -> bool:
        """True if ``response`` can be the final answer to a request with this SID."""
        if response[0] == 0x7F:
            return len(response) > 1 and response[1] == sid
        if response[0] != sid + 0x40:
            return False
        return sub is None or (len(response) > 1 and response[1] == sub)

    async def wait_unsolicited(self, timeout: float = 1.0) -> bytes:
        """
        Return the next PDU on rx_id that was not the answer to a request.

        Late answers and events that arrived during a request are returned
        first, in arrival order; otherwise the bus is read until ``timeout``
        seconds have passed. Raises :class:`TimeoutError` if nothing arrives.
        """
        async with self._request_lock:
            if self._unsolicited:
                return self._unsolicited.popleft()
            if self._bus is None:
                raise TransportError("UdsTester not open — use 'async with UdsTester(...) as ecu'")
            deadline = time.monotonic() + timeout
            recv = (self._recv_message_pdu
                    if getattr(self._bus, "is_message_transport", False)
                    else self._recv_isotp_pdu)
            return bytes(await recv(0x00, deadline, timeout))

    async def _recv_isotp_pdu(self, sid: int, deadline: float, timeout: float) -> bytes:
        """Reassemble one ISO-TP response PDU, or raise TimeoutError at deadline."""
        rx_frames: List[bytes] = []
        total_len: Optional[int] = None
        received: int = 0
        expected_sn: int = 1

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            result = await self._bus.recv(timeout=max(0.001, remaining))
            if result is None:
                continue

            frame_id, frame_data = result
            if frame_id != self._rx_id:
                continue

            self._log("RX", frame_id, frame_data)

            if not frame_data:
                continue

            pci_type = (frame_data[0] >> 4) & 0x0F

            if pci_type == 0x0:  # Single Frame
                return self._isotp.decode([frame_data])

            elif pci_type == 0x1:  # First Frame
                total_len = ((frame_data[0] & 0x0F) << 8) | frame_data[1]
                rx_frames = [frame_data]
                received = 6
                expected_sn = 1
                # Send FC CTS immediately
                fc_cts = self._isotp.flow_control_cts()
                self._log("TX-FC", self._fc_id, fc_cts)
                await self._bus.send(self._fc_id, fc_cts)
                # Extend deadline for multi-frame reception
                deadline = time.monotonic() + timeout

            elif pci_type == 0x2:  # Consecutive Frame
                if total_len is None:
                    continue
                sn = frame_data[0] & 0x0F
                if sn != expected_sn:
                    raise TransportError(
                        f"ISO-TP SN error: expected {expected_sn}, got {sn}"
                    )
                expected_sn = (expected_sn + 1) & 0x0F
                rx_frames.append(frame_data)
                cf_bytes = min(7, total_len - received)
                received += cf_bytes
                if received >= total_len:
                    return self._isotp.decode(rx_frames)

        raise TimeoutError(sid=sid, timeout=timeout)

    async def _await_flow_control(self, sid: int, timeout: float) -> Tuple[int, int]:
        """
        Wait for a Flow Control frame from the ECU during multi-frame TX.

        Honours WAIT (FS=1, bounded by N_WFTmax) and raises a dedicated
        exception on OVERFLOW (FS=2) so callers can tell it apart from a
        plain timeout. Filters on ``self._rx_id`` — unlike the pre-O-13 code,
        which read whatever frame arrived next and could misread a stray
        frame from another ECU as Flow Control.

        Returns:
            (block_size, st_min_raw) from a CTS (FS=0) Flow Control frame.
        """
        deadline = time.monotonic() + timeout
        wait_count = 0

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            result = await self._bus.recv(timeout=max(0.001, remaining))
            if result is None:
                continue

            frame_id, fc_data = result
            if frame_id != self._rx_id:
                continue

            if len(fc_data) < 1 or (fc_data[0] >> 4) != 0x3:
                raise TransportError(f"Expected Flow Control frame, got: {fc_data.hex()}")

            fc_type = fc_data[0] & 0x0F

            if fc_type == 0x00:  # CTS
                block_size = fc_data[1] if len(fc_data) > 1 else 0
                st_min_raw = fc_data[2] if len(fc_data) > 2 else 0
                return block_size, st_min_raw

            elif fc_type == 0x01:  # WAIT
                wait_count += 1
                if wait_count > _WFT_MAX:
                    raise TransportError(
                        f"Flow Control WAIT exceeded WFTmax={_WFT_MAX} "
                        f"({wait_count} WAIT frames received) for SID 0x{sid:02X}"
                    )
                # N_Bs restarts on every WAIT (ISO 15765-2 §9.6.5.2) — keep
                # waiting for the next FC instead of timing out.
                deadline = time.monotonic() + timeout
                continue

            elif fc_type == 0x02:  # OVERFLOW
                raise FlowControlOverflowError(
                    f"ECU rejected multi-frame transfer with Flow Control "
                    f"OVERFLOW for SID 0x{sid:02X}"
                )

            else:
                raise TransportError(f"Flow Control type {fc_type:#x} not supported")

        raise TimeoutError(sid=sid, timeout=timeout)

    async def _recv_message_pdu(self, sid: int, deadline: float, timeout: float) -> bytes:
        """
        Receive one response PDU over a message-oriented transport
        (is_message_transport).

        The transport (e.g. DoIP over TCP) carries whole UDS PDUs of any length,
        so there is no ISO-TP framing, flow control, or reassembly: return the
        next raw response from our rx_id.
        """
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            result = await self._bus.recv(timeout=max(0.001, remaining))
            if result is None:
                continue

            frame_id, response = result
            if frame_id != self._rx_id or not response:
                continue

            self._log("RX", frame_id, response)
            return response

        raise TimeoutError(sid=sid, timeout=timeout)

    def _check_nrc(self, response: bytes, sid: int) -> bytes:
        """Raise NrcError if response is negative (0x7F ...), else return."""
        if response and response[0] == 0x7F:
            resp_sid = response[1] if len(response) > 1 else sid
            nrc = response[2] if len(response) > 2 else 0x00
            name = _NRC_NAMES.get(nrc, f"unknownNrc_0x{nrc:02X}")
            raise NrcError(sid=resp_sid, nrc=nrc, name=name)
        return response

    async def _keepalive_loop(self) -> None:
        """Send TesterPresent (suppress response) every 2 seconds."""
        while True:
            await asyncio.sleep(2.0)
            try:
                await self.tester_present(suppress_response=True)
            except Exception:
                pass  # Never crash the keepalive

    # ── Session management ───────────────────────────────────────────────────

    async def session(self, session: Session) -> UdsResponse:
        """0x10 DiagnosticSessionControl."""
        pdu = bytes([0x10, int(session)])
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def reset(self, reset_type: ResetType = ResetType.SOFT) -> UdsResponse:
        """0x11 ECUReset."""
        pdu = bytes([0x11, int(reset_type)])
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    # ── Security ─────────────────────────────────────────────────────────────

    async def security_access(self, level: int) -> UdsResponse:
        """0x27 SecurityAccess — full seed/key exchange in one call."""
        seed_resp = await self.request_seed(level)
        seed = seed_resp.seed
        # Talking to VirtualBus means talking to xaloqi.sim — the placeholder
        # key is correct there by construction, so the "production ECU"
        # warning in derive_key() would be noise, not signal (O-12).
        key = derive_key(seed, level, quiet=isinstance(self._bus, VirtualBus))
        return await self.send_key(level, key)

    async def request_seed(self, level: int) -> SecuritySeedResponse:
        """0x27 SecurityAccess — seed request only.

        The seed is taken as whatever length the ECU returned (UDS mandates
        no fixed seed length) — `resp` here is already the exact reassembled
        PDU (IsoTpEngine.decode strips SF padding via the length nibble and
        truncates multi-frame to total_len), so there are never trailing pad
        bytes to trim off.
        """
        pdu = bytes([0x27, level * 2 - 1])
        resp = await self._request(pdu)
        if resp[0] != 0x67:
            raise TransportError(f"SecurityAccess seed response: expected 0x67, got 0x{resp[0]:02X}")
        seed = resp[2:]
        return SecuritySeedResponse(
            raw=resp,
            latency_ms=self._last_latency_ms, pending=self._last_pending,
            level=level,
            seed=seed,
        )

    async def send_key(self, level: int, key: bytes) -> UdsResponse:
        """0x27 SecurityAccess — key response only."""
        pdu = bytes([0x27, level * 2]) + key
        resp = await self._request(pdu)
        if resp[0] != 0x67:
            raise TransportError(f"SecurityAccess key response: expected 0x67, got 0x{resp[0]:02X}")
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    # ── Authentication (0x29, APCE unidirectional) ───────────────────────────

    async def authentication_configuration(self) -> UdsResponse:
        """0x29 0x08 authenticationConfiguration -> 69 08 <returnValue>."""
        resp = await self._request(bytes([0x29, 0x08]))
        self._expect_auth_response(resp, 0x08)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def verify_certificate_unidirectional(
        self, certificate: bytes, client_challenge: bytes = b"",
        communication_configuration: int = 0x00,
    ) -> AuthChallengeResponse:
        """0x29 0x01: send the tester certificate (DER); returns the server challenge."""
        pdu = (bytes([0x29, 0x01, communication_configuration & 0xFF])
               + len(certificate).to_bytes(2, "big") + bytes(certificate)
               + len(client_challenge).to_bytes(2, "big") + bytes(client_challenge))
        resp = await self._request(pdu)
        self._expect_auth_response(resp, 0x01)
        if len(resp) < 5:
            raise TransportError(f"Authentication 0x01 response too short ({len(resp)} bytes)")
        n = int.from_bytes(resp[3:5], "big")
        if len(resp) < 5 + n:
            raise TransportError("Authentication 0x01 response shorter than its challenge length")
        return AuthChallengeResponse(
            raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending,
            return_value=resp[2], challenge=resp[5:5 + n],
        )

    async def proof_of_ownership(self, proof: bytes, ephemeral_key: bytes = b"") -> UdsResponse:
        """0x29 0x03: send the proof (raw ECDSA r || s)."""
        pdu = (bytes([0x29, 0x03]) + len(proof).to_bytes(2, "big") + bytes(proof)
               + len(ephemeral_key).to_bytes(2, "big") + bytes(ephemeral_key))
        resp = await self._request(pdu)
        self._expect_auth_response(resp, 0x03)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def deauthenticate(self) -> UdsResponse:
        """0x29 0x00 deAuthenticate -> 69 00 10."""
        resp = await self._request(bytes([0x29, 0x00]))
        self._expect_auth_response(resp, 0x00)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def authenticate(self, certificate, private_key,
                           client_challenge: bytes = b"") -> UdsResponse:
        """0x29 APCE unidirectional in one call: 0x01 with the certificate,
        then 0x03 with the challenge signed by private_key.

        certificate: DER bytes or a PEM/DER file path. private_key: a
        pycryptodome ECC key, or a PEM/DER file path / bytes.
        """
        from ._auth import load_certificate, load_private_key, sign_challenge
        cert = load_certificate(certificate)
        key = private_key if hasattr(private_key, "has_private") else load_private_key(private_key)
        ch = await self.verify_certificate_unidirectional(cert, client_challenge)
        return await self.proof_of_ownership(sign_challenge(key, ch.challenge, client_challenge))

    @staticmethod
    def _expect_auth_response(resp: bytes, sub_function: int) -> None:
        if len(resp) < 3 or resp[0] != 0x69 or (resp[1] & 0x7F) != sub_function:
            raise TransportError(
                f"Authentication 0x{sub_function:02X} response: expected 69 {sub_function:02X} .., "
                f"got {resp[:3].hex(' ')}")

    # ── Data ─────────────────────────────────────────────────────────────────

    async def read_did(self, did_id: int) -> DidResponse:
        """0x22 ReadDataByIdentifier — single DID."""
        pdu = bytes([0x22, (did_id >> 8) & 0xFF, did_id & 0xFF])
        resp = await self._request(pdu)
        if resp[0] != 0x62:
            raise TransportError(f"ReadDID response: expected 0x62, got 0x{resp[0]:02X}")
        echo_id = int.from_bytes(resp[1:3], "big")
        if echo_id != did_id:
            raise TransportError(f"ReadDID echo mismatch: expected 0x{did_id:04X}, got 0x{echo_id:04X}")
        return DidResponse(
            raw=resp,
            latency_ms=self._last_latency_ms, pending=self._last_pending,
            did_id=did_id,
            data=resp[3:],
        )

    async def read_dids(self, did_ids: List[int]) -> Dict[int, DidResponse]:
        """0x22 ReadDataByIdentifier — multi-DID in a single UDS request."""
        pdu = bytes([0x22])
        for did_id in did_ids:
            pdu += bytes([(did_id >> 8) & 0xFF, did_id & 0xFF])
        resp = await self._request(pdu)
        if resp[0] != 0x62:
            raise TransportError(f"ReadDIDs response: expected 0x62, got 0x{resp[0]:02X}")

        results: Dict[int, DidResponse] = {}
        offset = 1  # skip SID 0x62
        for did_id in did_ids:
            echo_id = int.from_bytes(resp[offset:offset+2], "big")
            if echo_id != did_id:
                raise TransportError(f"ReadDIDs DID echo mismatch: expected 0x{did_id:04X}, got 0x{echo_id:04X}")
            offset += 2

            # Determine data length from config if available
            did_def = self._did_defs.get(did_id)
            if did_def is not None:
                data_len = did_def.data_length
                data = resp[offset:offset + data_len]
                offset += data_len
            else:
                # Can't know length without config — take remainder for last DID
                data = resp[offset:]
                offset = len(resp)

            results[did_id] = DidResponse(
                raw=resp,
                latency_ms=self._last_latency_ms, pending=self._last_pending,
                did_id=did_id,
                data=data,
            )

        return results

    async def write_did(self, did_id: int, data: bytes) -> UdsResponse:
        """0x2E WriteDataByIdentifier."""
        pdu = bytes([0x2E, (did_id >> 8) & 0xFF, did_id & 0xFF]) + data
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def read_memory_by_address(
        self,
        address: int,
        size: int,
        address_len: int = 4,
        size_len: int = 4,
    ) -> MemoryResponse:
        """0x23 ReadMemoryByAddress — read size bytes starting at address.

        Args:
            address:     Memory address to read from (big-endian in PDU).
            size:        Number of bytes to read.
            address_len: Width of the memoryAddress field in bytes (1–4). Default: 4.
            size_len:    Width of the memorySize field in bytes (1–4). Default: 4.

        Returns:
            MemoryResponse with address and data fields.

        Raises:
            NrcError:       ECU returned a negative response (e.g. 0x33 securityAccessDenied,
                            0x31 requestOutOfRange, 0x7F serviceNotSupportedInActiveSession).
            TransportError: Response SID was not 0x63.
        """
        alfid = (size_len << 4) | address_len
        pdu = bytes([0x23, alfid])
        pdu += address.to_bytes(address_len, "big")
        pdu += size.to_bytes(size_len, "big")
        resp = await self._request(pdu)
        if resp[0] != 0x63:
            raise TransportError(
                f"ReadMemoryByAddress response: expected 0x63, got 0x{resp[0]:02X}"
            )
        return MemoryResponse(
            raw=resp,
            latency_ms=self._last_latency_ms, pending=self._last_pending,
            address=address,
            data=resp[1:],
        )

    async def write_memory_by_address(
        self,
        address: int,
        data: bytes,
        address_len: int = 4,
        size_len: int = 4,
    ) -> UdsResponse:
        """0x3D WriteMemoryByAddress — write data to address.

        Args:
            address:     Memory address to write to (big-endian in PDU).
            data:        Bytes to write; len(data) is used as memorySize.
            address_len: Width of the memoryAddress field in bytes (1–4). Default: 4.
            size_len:    Width of the memorySize field in bytes (1–4). Default: 4.

        Returns:
            UdsResponse. The raw bytes contain the echo:
            [0x7D, alfid, memoryAddress..., memorySize...].

        Raises:
            NrcError:       ECU returned a negative response.
            TransportError: Response SID was not 0x7D.
        """
        alfid = (size_len << 4) | address_len
        pdu = bytes([0x3D, alfid])
        pdu += address.to_bytes(address_len, "big")
        pdu += len(data).to_bytes(size_len, "big")
        pdu += data
        resp = await self._request(pdu)
        if resp[0] != 0x7D:
            raise TransportError(
                f"WriteMemoryByAddress response: expected 0x7D, got 0x{resp[0]:02X}"
            )
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    # ── DTCs ─────────────────────────────────────────────────────────────────

    async def read_dtcs(
        self,
        status_mask: Union[int, DtcStatusMask] = DtcStatusMask.ALL,
    ) -> DtcResponse:
        """0x19 ReadDTCInformation — sub-function 0x02."""
        pdu = bytes([0x19, 0x02, int(status_mask)])
        resp = await self._request(pdu)
        if resp[0] != 0x59:
            raise TransportError(f"ReadDTCs response: expected 0x59, got 0x{resp[0]:02X}")

        dtcs: List[DtcRecord] = []
        # resp: [0x59, sub_fn, dtc_status_availability_mask, DTC[3], status, DTC[3], status, ...]
        offset = 3  # skip SID, sub_fn, status_avail_mask
        while offset + 3 < len(resp):
            code = int.from_bytes(resp[offset:offset+3], "big")
            status = resp[offset+3]
            offset += 4
            dtcs.append(DtcRecord(code=code, status_mask=status, description=""))

        return DtcResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending, dtcs=dtcs)

    async def clear_dtcs(self, group: int = 0xFFFFFF) -> UdsResponse:
        """0x14 ClearDiagnosticInformation."""
        pdu = bytes([0x14, (group >> 16) & 0xFF, (group >> 8) & 0xFF, group & 0xFF])
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def read_dtcs_fault_counter(self) -> FaultDetectionCounterResponse:
        """0x19/0x14 reportDTCFaultDetectionCounter.

        Returns pre-confirmed DTCs (testFailed == 0, counter < 0xFF) with their
        fault detection counter value. Response has NO DTCStatusAvailabilityMask
        byte — 4-byte records start immediately after [0x59, 0x14].
        """
        resp = await self._read_dtc_info(bytes([0x19, 0x14]), "ReadDTCFaultCounter")
        records: List[FaultDetectionCounterRecord] = []
        # resp: [0x59, 0x14, {dtc3B, counter}...] — no availability mask
        offset = 2
        while offset + 3 < len(resp):
            code    = int.from_bytes(resp[offset:offset + 3], "big")
            counter = resp[offset + 3]
            offset += 4
            records.append(FaultDetectionCounterRecord(code=code, counter=counter))
        return FaultDetectionCounterResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending, records=records)

    async def read_dtcs_permanent(self) -> DtcResponse:
        """0x19/0x15 reportDTCWithPermanentStatus.

        Returns DTCs marked permanent (not clearable by SID 0x14). Same 4-byte
        record format as 0x02; availability mask is at byte 2.
        """
        resp = await self._read_dtc_info(bytes([0x19, 0x15]), "ReadDTCPermanentStatus")
        dtcs: List[DtcRecord] = []
        # resp: [0x59, 0x15, availMask, {dtc3B, statusByte}...] — same layout as 0x02
        offset = 3
        while offset + 3 < len(resp):
            code   = int.from_bytes(resp[offset:offset + 3], "big")
            status = resp[offset + 3]
            offset += 4
            dtcs.append(DtcRecord(code=code, status_mask=status, description=""))
        return DtcResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending, dtcs=dtcs)

    # ── DTC records [Xaloqi/EDS#388] ─────────────────────────────────────────

    async def _read_dtc_info(self, pdu: bytes, what: str) -> bytes:
        resp = await self._request(pdu)
        if resp[0] != 0x59 or len(resp) < 2 or resp[1] != pdu[1]:
            raise TransportError(f"{what} response: expected 59 {pdu[1]:02X}, got {resp[:2].hex(' ')}")
        return resp

    async def read_dtc_snapshot_ids(self) -> DtcSnapshotIdResponse:
        """0x19 0x03 reportDTCSnapshotIdentification: every stored (DTC, record)."""
        resp = await self._read_dtc_info(bytes([0x19, 0x03]), "ReadDTCSnapshotIdentification")
        body = resp[2:]
        records = [DtcSnapshotIdentification(int.from_bytes(body[i:i + 3], "big"), body[i + 3])
                   for i in range(0, len(body) - 3, 4)]
        return DtcSnapshotIdResponse(raw=resp, latency_ms=self._last_latency_ms,
                                     pending=self._last_pending, records=records)

    async def read_dtc_snapshot(
        self, code: int, record_number: int = 0xFF,
        did_lengths: Optional[Dict[int, int]] = None,
    ) -> DtcDataResponse:
        """0x19 0x04 reportDTCSnapshotRecordByDTCNumber.

        Response: ``59 04 DTC(3) status {recNo nIds {DID(2) data}*}*``. The
        DIDs' data lengths are not on the wire: pass ``did_lengths`` (DID ->
        bytes) to split the records; without them only ``payload`` is set,
        unless the request named one record (its data is then the rest).
        """
        pdu = bytes([0x19, 0x04]) + code.to_bytes(3, "big") + bytes([record_number])
        resp = await self._read_dtc_info(pdu, "ReadDTCSnapshotRecord")
        return _parse_dtc_records(resp, self, snapshot=True, lengths=did_lengths or {},
                                  single=record_number != 0xFF)

    async def read_dtc_stored_data(
        self, record_number: int = 0xFF,
        did_lengths: Optional[Dict[int, int]] = None,
    ) -> DtcStoredDataResponse:
        """0x19 0x05 reportDTCStoredDataByRecordNumber [Xaloqi/EDS#734].

        Request ``19 05 <recNo>`` (0x01..0xFE, or 0xFF for every record).
        Response ``59 05 {recNo DTC(3) status nIds {DID(2) data}*}*``; a
        supported number with nothing stored answers ``59 05 <recNo>`` alone,
        which is a result (``entries == []``), not an error. The DIDs' data
        lengths are not on the wire: pass ``did_lengths`` (DID -> bytes) to
        split the entries; without them only ``payload`` is set. An unknown
        number is NRC 0x31, an ECU without stored-data records NRC 0x12.
        """
        pdu = bytes([0x19, 0x05, record_number])
        resp = await self._read_dtc_info(pdu, "ReadDTCStoredData")
        return _parse_dtc_stored_data(resp, self, record_number, did_lengths or {})

    async def read_dtc_extdata(
        self, code: int, record_number: int = 0xFF,
        record_lengths: Optional[Dict[int, int]] = None,
    ) -> DtcDataResponse:
        """0x19 0x06 reportDTCExtDataRecordByDTCNumber.

        Response: ``59 06 DTC(3) status {recNo data}*``. Pass
        ``record_lengths`` (record number -> bytes) to split several records;
        a request for one record needs none. 0xFE asks for the OBD records.
        """
        pdu = bytes([0x19, 0x06]) + code.to_bytes(3, "big") + bytes([record_number])
        resp = await self._read_dtc_info(pdu, "ReadDTCExtDataRecord")
        return _parse_dtc_records(resp, self, snapshot=False, lengths=record_lengths or {},
                                  single=record_number not in (0xFE, 0xFF))

    async def read_dtc_extdata_by_record(
        self, record_number: int, length: Optional[int] = None,
    ) -> DtcExtDataByRecordResponse:
        """0x19 0x16 reportDTCExtDataRecordByRecordNumber: every DTC with this
        extended-data record stored. Response ``59 16 recNo {DTC(3) status data}*``;
        ``length`` (the record's data bytes) splits it per DTC."""
        resp = await self._read_dtc_info(bytes([0x19, 0x16, record_number]),
                                         "ReadDTCExtDataRecordByRecordNumber")
        payload = resp[3:]
        entries: List[DtcExtDataByRecordEntry] = []
        complete = True
        if length is not None:
            size = 4 + length
            for i in range(0, len(payload), size):
                chunk = payload[i:i + size]
                if len(chunk) != size:
                    complete = False
                    break
                entries.append(DtcExtDataByRecordEntry(
                    int.from_bytes(chunk[0:3], "big"), chunk[3], bytes(chunk[4:])))
        elif payload:
            complete = False          # the record length is not on the wire
        return DtcExtDataByRecordResponse(
            raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending,
            record_number=resp[2] if len(resp) > 2 else record_number,
            payload=bytes(payload), entries=entries, complete=complete)

    async def read_dtc_extdata_supported(self, record_number: int) -> DtcResponse:
        """0x19 0x1A reportSupportedDTCExtDataRecord: the DTCs that support
        this extended-data record. Response ``59 1A availMask [recNo {DTC(3) status}*]``
        (no recNo when no DTC supports it)."""
        resp = await self._read_dtc_info(bytes([0x19, 0x1A, record_number]),
                                         "ReadSupportedDTCExtDataRecord")
        body = resp[4:]
        dtcs = [DtcRecord(code=int.from_bytes(body[i:i + 3], "big"), status_mask=body[i + 3],
                          description="") for i in range(0, len(body) - 3, 4)]
        return DtcResponse(raw=resp, latency_ms=self._last_latency_ms,
                           pending=self._last_pending, dtcs=dtcs)

    # ── I/O control ──────────────────────────────────────────────────────────

    async def io_control(self, did: int, param: int, data: bytes = b"") -> IoControlResponse:
        """0x2F InputOutputControlByIdentifier.

        ``param`` is the inputOutputControlParameter: 0x00 returnControlToECU,
        0x01 resetToDefault, 0x02 freezeCurrentState, 0x03
        shortTermAdjustment (``data`` = the controlState). No
        controlEnableMaskRecord is sent. Returns the controlState the ECU
        echoes after DID and parameter.
        """
        pdu = bytes([0x2F, (did >> 8) & 0xFF, did & 0xFF, param & 0xFF]) + bytes(data)
        resp = await self._request(pdu)
        if resp[0] != 0x6F or resp[1:3] != pdu[1:3]:
            raise TransportError(f"InputOutputControl response: expected 6F {pdu[1:3].hex(' ')}, "
                                 f"got {resp[:3].hex(' ')}")
        return IoControlResponse(raw=resp, latency_ms=self._last_latency_ms,
                                 pending=self._last_pending, did=did,
                                 param=resp[3] if len(resp) > 3 else param,
                                 control_state=bytes(resp[4:]))

    # ── Routines ─────────────────────────────────────────────────────────────

    async def routine_control(
        self,
        routine_id: int,
        control_type: RoutineControl = RoutineControl.START,
        option_record: bytes = b"",
    ) -> RoutineResponse:
        """0x31 RoutineControl."""
        pdu = bytes([
            0x31,
            int(control_type),
            (routine_id >> 8) & 0xFF,
            routine_id & 0xFF,
        ]) + option_record
        resp = await self._request(pdu)
        if resp[0] != 0x71:
            raise TransportError(f"RoutineControl response: expected 0x71, got 0x{resp[0]:02X}")
        return RoutineResponse(
            raw=resp,
            latency_ms=self._last_latency_ms, pending=self._last_pending,
            routine_id=routine_id,
            control_type=int(control_type),
            status_record=resp[4:] if len(resp) > 4 else b"",
        )

    # ── Communication control ─────────────────────────────────────────────────

    async def comm_control(
        self,
        control_type: CommControlType,
        comm_type: int = 0x01,
    ) -> UdsResponse:
        """0x28 CommunicationControl."""
        pdu = bytes([0x28, int(control_type), comm_type])
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def read_periodic(
        self,
        rate: Union[PeriodicRate, int],
        dids: List[int],
        window: float,
        periodic_can_id: int,
    ) -> PeriodicResponse:
        """0x2A ReadDataByPeriodicIdentifier: start, collect for ``window``, stop.

        Sends ``2A <rate> <pDID...>``, then collects the periodic messages on
        ``periodic_can_id`` for ``window`` seconds (UUDT ``[pDID, data...]``, no
        ISO-TP, no 0x6A; ISO 14229-3 Table 3), then ``2A 04 <pDID...>``
        (stopSending). The three run under one hold of the bus lock: a message
        that arrives between the positive response and a later collect call
        would be dropped by the request path, so they are not separate calls.
        The subscription is stopped even if the collection fails.

        ``dids`` are periodic DIDs, 0xF200-0xF2FF or just the low byte.
        Raises NrcError if the ECU refuses the start (a refused start has
        nothing to stop). Not available on message transports (DoIP).
        """
        if getattr(self._bus, "is_message_transport", False):
            raise TransportError("0x2A periodic messages need a CAN transport")
        if window <= 0:
            raise ValueError(f"window must be > 0, got {window}")
        mode = int(PeriodicRate(rate))
        pids = []
        for d in dids:
            if 0xF200 <= d <= 0xF2FF:
                d &= 0xFF
            if not 0 <= d <= 0xFF:
                raise ValueError(f"not a periodic DID (0xF200-0xF2FF or 0x00-0xFF): 0x{d:X}")
            pids.append(d)
        if not pids:
            raise ValueError("read_periodic needs at least one periodic DID")
        stop_pdu = bytes([0x2A, 0x04]) + bytes(pids)

        async with self._request_lock:
            resp = await self._request_locked(bytes([0x2A, mode]) + bytes(pids))
            if resp[0] != 0x6A:
                raise TransportError(f"ReadDataByPeriodicIdentifier response: expected 0x6A, got 0x{resp[0]:02X}")
            latency, pending = self._last_latency_ms, self._last_pending
            frames: List[PeriodicFrame] = []
            t0 = time.monotonic()
            try:
                while True:
                    left = window - (time.monotonic() - t0)
                    if left <= 0:
                        break
                    result = await self._bus.recv(timeout=max(0.001, left))
                    if result is None:
                        continue
                    can_id, data = result
                    if can_id != periodic_can_id or not data:
                        continue
                    self._log("RX", can_id, data)
                    frames.append(PeriodicFrame(time.monotonic() - t0, data[0], bytes(data[1:])))
            except BaseException:
                try:
                    await self._request_locked(stop_pdu)
                except UdsError:
                    pass
                raise
            await self._request_locked(stop_pdu)
        return PeriodicResponse(
            raw=resp, latency_ms=latency, pending=pending, frames=frames,
            window_s=window, rate=mode, pids=tuple(pids), periodic_can_id=periodic_can_id)

    async def tester_present(self, suppress_response: bool = False) -> UdsResponse:
        """0x3E TesterPresent."""
        pdu = bytes([0x3E, 0x80 if suppress_response else 0x00])
        if suppress_response:
            # Fire-and-forget — ECU does not respond. This path bypasses
            # _request(), so it must take the bus lock itself: it is the one
            # the background keepalive uses, and without the lock it would
            # write a Single Frame straight into the middle of an in-progress
            # multi-frame TX now that STmin/BlockSize make that TX yield.
            async with self._request_lock:
                if getattr(self._bus, "is_message_transport", False):
                    self._log("TX", self._tx_id, pdu)
                    await self._bus.send(self._tx_id, pdu)
                else:
                    frames = self._isotp.encode(pdu)
                    for f in frames:
                        self._log("TX", self._tx_id, f)
                        await self._bus.send(self._tx_id, f)
            return UdsResponse(raw=b"", latency_ms=0.0)
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def dtc_settings(self, setting_type: int) -> UdsResponse:
        """0x85 ControlDTCSetting. setting_type: 0x01=on, 0x02=off."""
        pdu = bytes([0x85, setting_type])
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    # ── Firmware update ───────────────────────────────────────────────────────

    async def request_download(
        self,
        memory_address: int,
        memory_size: int,
        compression: int = 0x00,
        encrypting: int = 0x00,
    ) -> UdsResponse:
        """0x34 RequestDownload."""
        data_format = (compression << 4) | encrypting
        # addressAndLengthFormatIdentifier: high nibble = memorySize length, low = memoryAddress length
        addr_len = 4
        size_len = 4
        alfi = (size_len << 4) | addr_len
        pdu = bytes([0x34, data_format, alfi])
        pdu += memory_address.to_bytes(addr_len, "big")
        pdu += memory_size.to_bytes(size_len, "big")
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def request_upload(
        self,
        memory_address: int,
        memory_size: int,
        compression: int = 0x00,
        encrypting: int = 0x00,
    ) -> UdsResponse:
        """0x35 RequestUpload.

        Mirror of RequestDownload: same request layout (dataFormatIdentifier +
        addressAndLengthFormatIdentifier + memoryAddress + memorySize), but the
        subsequent 0x36 TransferData blocks flow ECU → tester. Completes the DFU
        verify loop (download firmware, then upload it back to check it).
        """
        data_format = (compression << 4) | encrypting
        addr_len = 4
        size_len = 4
        alfi = (size_len << 4) | addr_len
        pdu = bytes([0x35, data_format, alfi])
        pdu += memory_address.to_bytes(addr_len, "big")
        pdu += memory_size.to_bytes(size_len, "big")
        resp = await self._request(pdu)
        if resp and resp[0] != 0x75:
            raise TransportError(f"RequestUpload response: expected 0x75, got 0x{resp[0]:02X}")
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def transfer_data(
        self,
        block_sequence: int,
        data: bytes,
    ) -> UdsResponse:
        """0x36 TransferData — single block."""
        pdu = bytes([0x36, block_sequence & 0xFF]) + data
        resp = await self._request(pdu)
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def transfer_exit(self) -> UdsResponse:
        """0x37 RequestTransferExit."""
        resp = await self._request(bytes([0x37]))
        return UdsResponse(raw=resp, latency_ms=self._last_latency_ms, pending=self._last_pending)

    async def transfer_firmware(
        self,
        data: bytes,
        memory_address: int,
        block_size: int = 0xFFF,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> UdsResponse:
        """Complete firmware transfer: request_download + N*transfer_data + transfer_exit.

        Blocks carry at most `block_size` bytes, and never more than the ECU's
        maxNumberOfBlockLength from the 0x34 answer allows: that length counts
        the SID and the blockSequenceCounter, so a block carries it minus 2
        (an EDS ECU: 0x0102, 256 bytes; TestLab#159).
        """
        resp = await self.request_download(memory_address, len(data))
        ecu_max = _max_block_data_len(resp.raw)
        if ecu_max is not None:
            block_size = min(block_size, ecu_max)

        total = len(data)
        sent = 0
        block_num = 1

        while sent < total:
            chunk = data[sent:sent + block_size]
            await self.transfer_data(block_num, chunk)
            sent += len(chunk)
            block_num = (block_num + 1) & 0xFF  # wraps at 0xFF → 0x00
            if progress_cb is not None:
                progress_cb(sent, total)

        return await self.transfer_exit()

    # ── Raw access ────────────────────────────────────────────────────────────

    async def raw_request(
        self,
        pdu: bytes,
        timeout: Optional[float] = None,
    ) -> bytes:
        """Send raw UDS PDU, return raw response PDU."""
        return await self._request(pdu, timeout=timeout)

    async def raw_exchange(
        self,
        pdu: bytes,
        timeout: Optional[float] = None,
    ) -> bytes:
        """
        Send a raw UDS PDU, return raw response bytes -- never raises for a
        negative response or a timeout, unlike raw_request().

        For a byte-exact conformance check, an NRC *is* the expected,
        correct answer for several vectors (e.g. an unsupported SID must
        come back as exactly ``7F <SID> 11``) -- raising an exception and
        discarding those three bytes is the wrong shape for that caller.
        A negative response reconstructs byte-identically from NrcError's
        own fields (the fixed 3-byte ISO 14229-1 negative-response form
        leaves nothing else to reconstruct). A timeout returns b"" --
        indistinguishable here from a suppressed positive response
        (suppressPosRspMsgIndicationBit), which also returns b"" from
        _request(); conformance_vectors.runner's own vectors never need to
        tell the two apart. See xaloqi.tester.conformance.
        """
        try:
            return await self._request(pdu, timeout=timeout)
        except NrcError as exc:
            return bytes([0x7F, exc.sid, exc.nrc])
        except TimeoutError:
            return b""


# ---------------------------------------------------------------------------
# SyncUdsTester — synchronous facade
# ---------------------------------------------------------------------------

class SyncUdsTester:
    """
    Synchronous facade over UdsTester. Returned by UdsTester.sync().
    All methods have identical signatures but are not async.
    """

    def __init__(self, async_tester: UdsTester) -> None:
        self._async_tester = async_tester
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def __enter__(self) -> "SyncUdsTester":
        self._loop = asyncio.new_event_loop()
        self._loop.run_until_complete(self._async_tester.__aenter__())
        return self

    def __exit__(self, *args) -> None:
        if self._loop is not None:
            self._loop.run_until_complete(self._async_tester.__aexit__(*args))
            self._loop.close()
            self._loop = None

    def _run(self, coro):
        return self._loop.run_until_complete(coro)

    def session(self, session: Session) -> UdsResponse:
        return self._run(self._async_tester.session(session))

    def reset(self, reset_type: ResetType = ResetType.SOFT) -> UdsResponse:
        return self._run(self._async_tester.reset(reset_type))

    def security_access(self, level: int) -> UdsResponse:
        return self._run(self._async_tester.security_access(level))

    def request_seed(self, level: int) -> SecuritySeedResponse:
        return self._run(self._async_tester.request_seed(level))

    def send_key(self, level: int, key: bytes) -> UdsResponse:
        return self._run(self._async_tester.send_key(level, key))

    def authenticate(self, certificate, private_key, client_challenge: bytes = b"") -> UdsResponse:
        return self._run(self._async_tester.authenticate(certificate, private_key, client_challenge))

    def deauthenticate(self) -> UdsResponse:
        return self._run(self._async_tester.deauthenticate())

    def read_did(self, did_id: int) -> DidResponse:
        return self._run(self._async_tester.read_did(did_id))

    def read_dids(self, did_ids: List[int]) -> Dict[int, DidResponse]:
        return self._run(self._async_tester.read_dids(did_ids))

    def write_did(self, did_id: int, data: bytes) -> UdsResponse:
        return self._run(self._async_tester.write_did(did_id, data))

    def read_memory_by_address(
        self,
        address: int,
        size: int,
        address_len: int = 4,
        size_len: int = 4,
    ) -> MemoryResponse:
        return self._run(self._async_tester.read_memory_by_address(address, size, address_len, size_len))

    def write_memory_by_address(
        self,
        address: int,
        data: bytes,
        address_len: int = 4,
        size_len: int = 4,
    ) -> UdsResponse:
        return self._run(self._async_tester.write_memory_by_address(address, data, address_len, size_len))

    def read_dtcs(self, status_mask: Union[int, DtcStatusMask] = DtcStatusMask.ALL) -> DtcResponse:
        return self._run(self._async_tester.read_dtcs(status_mask))

    def clear_dtcs(self, group: int = 0xFFFFFF) -> UdsResponse:
        return self._run(self._async_tester.clear_dtcs(group))

    def read_dtcs_fault_counter(self) -> FaultDetectionCounterResponse:
        return self._run(self._async_tester.read_dtcs_fault_counter())

    def read_dtcs_permanent(self) -> DtcResponse:
        return self._run(self._async_tester.read_dtcs_permanent())

    def read_dtc_snapshot_ids(self) -> DtcSnapshotIdResponse:
        return self._run(self._async_tester.read_dtc_snapshot_ids())

    def read_dtc_stored_data(self, record_number: int = 0xFF,
                             did_lengths: Optional[Dict[int, int]] = None) -> DtcStoredDataResponse:
        return self._run(self._async_tester.read_dtc_stored_data(record_number, did_lengths))

    def read_dtc_snapshot(self, code: int, record_number: int = 0xFF,
                          did_lengths: Optional[Dict[int, int]] = None) -> DtcDataResponse:
        return self._run(self._async_tester.read_dtc_snapshot(code, record_number, did_lengths))

    def read_dtc_extdata(self, code: int, record_number: int = 0xFF,
                         record_lengths: Optional[Dict[int, int]] = None) -> DtcDataResponse:
        return self._run(self._async_tester.read_dtc_extdata(code, record_number, record_lengths))

    def read_dtc_extdata_by_record(self, record_number: int,
                                   length: Optional[int] = None) -> DtcExtDataByRecordResponse:
        return self._run(self._async_tester.read_dtc_extdata_by_record(record_number, length))

    def read_dtc_extdata_supported(self, record_number: int) -> DtcResponse:
        return self._run(self._async_tester.read_dtc_extdata_supported(record_number))

    def io_control(self, did: int, param: int, data: bytes = b"") -> IoControlResponse:
        return self._run(self._async_tester.io_control(did, param, data))

    def routine_control(
        self,
        routine_id: int,
        control_type: RoutineControl = RoutineControl.START,
        option_record: bytes = b"",
    ) -> RoutineResponse:
        return self._run(self._async_tester.routine_control(routine_id, control_type, option_record))

    def read_periodic(self, rate: Union[PeriodicRate, int], dids: List[int],
                      window: float, periodic_can_id: int) -> PeriodicResponse:
        return self._run(self._async_tester.read_periodic(rate, dids, window, periodic_can_id))

    def tester_present(self, suppress_response: bool = False) -> UdsResponse:
        return self._run(self._async_tester.tester_present(suppress_response))

    def comm_control(self, control_type: CommControlType, comm_type: int = 0x01) -> UdsResponse:
        return self._run(self._async_tester.comm_control(control_type, comm_type))

    def dtc_settings(self, setting_type: int) -> UdsResponse:
        return self._run(self._async_tester.dtc_settings(setting_type))

    def request_download(
        self, memory_address: int, memory_size: int,
        compression: int = 0x00, encrypting: int = 0x00,
    ) -> UdsResponse:
        return self._run(self._async_tester.request_download(memory_address, memory_size, compression, encrypting))

    def request_upload(
        self, memory_address: int, memory_size: int,
        compression: int = 0x00, encrypting: int = 0x00,
    ) -> UdsResponse:
        return self._run(self._async_tester.request_upload(memory_address, memory_size, compression, encrypting))

    def transfer_data(self, block_sequence: int, data: bytes) -> UdsResponse:
        return self._run(self._async_tester.transfer_data(block_sequence, data))

    def transfer_exit(self) -> UdsResponse:
        return self._run(self._async_tester.transfer_exit())

    def transfer_firmware(
        self,
        data: bytes,
        memory_address: int,
        block_size: int = 0xFFF,
        progress_cb: Optional[Callable] = None,
    ) -> UdsResponse:
        return self._run(self._async_tester.transfer_firmware(data, memory_address, block_size, progress_cb))

    def raw_request(self, pdu: bytes, timeout: Optional[float] = None) -> bytes:
        return self._run(self._async_tester.raw_request(pdu, timeout))

    def raw_exchange(self, pdu: bytes, timeout: Optional[float] = None) -> bytes:
        return self._run(self._async_tester.raw_exchange(pdu, timeout))
