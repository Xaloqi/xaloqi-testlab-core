# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
behaviour.py -- layer 2 of the conformance matrix: ISO 14229-1 behaviour
checks that read every stack-specific fact from a profile (profile.py).

Layer 1 (vectors.py, runner.py) asks "are these exact bytes right?". This
layer asks "does the server behave as the standard says?": session
transitions, S3, NRC order, suppressPosRsp, functional addressing. A check
drives a short exchange and judges each answer. No check hard-codes a
stack's data: the DID, the sessions, the security level and its key, the
DTCs and the timing all come from the profile.

Each check cites the clause it tests and summarises what that clause asks,
in our own words. A summary is our reading; the clause is the authority,
and a maintainer can dispute a check by pointing at it.

Outcomes, per check:

  pass            -- every step answered as the clause asks.
  fail            -- a step did not; the detail names the step, the bytes
                     sent, the bytes expected and the bytes received.
  not configured  -- the profile does not declare what the check needs
                     (this sample configuration does not offer it). Never
                     a failure.
  not applicable  -- the profile says, with a reason, that the check does
                     not apply to this configuration.

Security-relevant checks (security_relevant=True) report their pass/fail
only when the caller asks for a private report (see format_report): a
security failure is never printed into a log that may be public.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional, Protocol, Sequence, Tuple, Union

from .profile import Profile

PASS = "pass"
FAIL = "fail"
NOT_CONFIGURED = "not configured"
NOT_APPLICABLE = "not applicable"
WITHHELD = "withheld"

# ISO 14229-1 values the checks use. These are the standard's, not a stack's.
SID_DSC = 0x10
SID_ECU_RESET = 0x11
SID_RDBI = 0x22
SID_TESTER_PRESENT = 0x3E
SPRMIB = 0x80                      # suppressPosRspMsgIndicationBit
ISO_RESERVED_SESSION = 0x3F        # sessionType 0x05-0x3F: ISO reserved
NRC_SNS = 0x11                     # serviceNotSupported
NRC_SFNS = 0x12                    # subFunctionNotSupported
NRC_IMLOIF = 0x13                  # incorrectMessageLengthOrInvalidFormat
NRC_SNSIAS = 0x7F                  # serviceNotSupportedInActiveSession


def _hex(b: bytes) -> str:
    return b.hex(" ").upper() if b else "(nothing)"


# ---------------------------------------------------------------------------
# Transport seam
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exchange:
    """One request and what came back. ``response`` is b"" when nothing came
    within the timeout (a suppressed response looks the same)."""

    request: bytes
    response: bytes
    functional: bool = False
    latency_ms: Optional[float] = None
    pending_count: int = 0
    pending_gaps_ms: Tuple[float, ...] = ()


class Link(Protocol):
    has_functional: bool

    async def exchange(self, pdu: bytes, *, functional: bool, timeout_s: float) -> Exchange: ...


class UdsTesterLink:
    """A Link over ``xaloqi.tester.UdsTester`` on any free ``CanBus``: one
    tester for physical requests and, when the profile declares a
    functional request ID, a second on the same bus for functional ones."""

    def __init__(self, bus, profile: Profile) -> None:
        from xaloqi.tester import UdsTester

        a = profile.addressing
        p2_star_s = (profile.timing.p2_star_ms or 5000) / 1000.0
        kw = dict(
            keepalive=False,
            timeout=profile.response_timeout_ms / 1000.0,
            p2_star_timeout=p2_star_s + 1.0,
            max_pending=max(30.0, 4 * p2_star_s),
        )
        self._bus = bus
        self._phys = UdsTester(interface=bus, rx_id=a.response_id, tx_id=a.physical_request_id, **kw)
        self._func = (
            UdsTester(interface=bus, rx_id=a.response_id, tx_id=a.functional_request_id,
                      fc_id=a.physical_request_id, **kw)
            if a.functional_request_id is not None else None
        )
        self.has_functional = self._func is not None

    async def __aenter__(self) -> "UdsTesterLink":
        await self._phys.__aenter__()
        if self._func is not None:
            await self._func.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._func is not None:
            await self._func.__aexit__(*exc)
        await self._phys.__aexit__(*exc)

    async def _drain(self) -> None:
        # A late answer from an earlier step must not be read as the answer
        # to the next request.
        for _ in range(64):
            if await self._bus.recv(timeout=0.005) is None:
                return

    async def exchange(self, pdu: bytes, *, functional: bool, timeout_s: float) -> Exchange:
        tester = self._func if functional else self._phys
        if tester is None:
            raise RuntimeError("no functional request ID in the profile")
        await self._drain()
        resp = await tester.raw_exchange(pdu, timeout_s)
        pending = getattr(tester, "_last_pending", None)
        return Exchange(
            request=pdu,
            response=resp,
            functional=functional,
            latency_ms=getattr(tester, "_last_latency_ms", None) if resp else None,
            pending_count=getattr(pending, "count", 0) if resp else 0,
            pending_gaps_ms=tuple(getattr(pending, "gaps_ms", ())) if resp else (),
        )


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


class CheckFailed(Exception):
    pass


class NotConfigured(Exception):
    pass


class NotApplicable(Exception):
    pass


class Ctx:
    """What a check sees: the profile, the link, and helpers that record a
    transcript of every exchange for the report."""

    def __init__(self, link: Link, profile: Profile) -> None:
        self.link = link
        self.profile = profile
        self.transcript: List[str] = []
        self._t0 = time.monotonic()

    # -- configuration -----------------------------------------------------

    def need(self, value, what: str):
        if value is None or value == [] or value is False:
            raise NotConfigured(f"the profile does not declare {what}")
        return value

    # -- exchanges ---------------------------------------------------------

    def _note(self, text: str) -> None:
        self.transcript.append(f"{(time.monotonic() - self._t0) * 1000:8.0f} ms  {text}")

    async def send(self, pdu: Union[str, bytes], *, functional: bool = False,
                   timeout_ms: Optional[int] = None) -> Exchange:
        if isinstance(pdu, str):
            pdu = bytes.fromhex(pdu)
        timeout = (timeout_ms if timeout_ms is not None else self.profile.response_timeout_ms) / 1000.0
        ex = await self.link.exchange(pdu, functional=functional, timeout_s=timeout)
        tag = "F" if functional else "P"
        extra = f"  ({ex.pending_count} x 0x78)" if ex.pending_count else ""
        self._note(f"{tag} -> {_hex(pdu)}   <- {_hex(ex.response)}{extra}")
        return ex

    async def expect(self, pdu: Union[str, bytes], want: Union[str, bytes], step: str, *,
                     exact: bool = True, functional: bool = False,
                     timeout_ms: Optional[int] = None) -> Exchange:
        if isinstance(want, str):
            want = bytes.fromhex(want)
        ex = await self.send(pdu, functional=functional, timeout_ms=timeout_ms)
        got = ex.response if exact else ex.response[: len(want)]
        if got != want:
            kind = "" if exact else " (prefix)"
            self.fail(f"{step}: sent {_hex(ex.request)}, expected{kind} {_hex(want)}, "
                      f"got {_hex(ex.response)}")
        return ex

    async def expect_silence(self, pdu: Union[str, bytes], step: str, *,
                             functional: bool = False) -> Exchange:
        ex = await self.send(pdu, functional=functional, timeout_ms=self.profile.silence_ms)
        if ex.response:
            self.fail(f"{step}: sent {_hex(ex.request)}, expected no response within "
                      f"{self.profile.silence_ms} ms, got {_hex(ex.response)}")
        return ex

    async def sleep_ms(self, ms: float) -> None:
        self._note(f"   (idle {ms:.0f} ms)")
        await asyncio.sleep(ms / 1000.0)

    def fail(self, msg: str):
        raise CheckFailed(msg)

    # -- sessions ----------------------------------------------------------

    async def enter(self, session: int, step: str) -> Exchange:
        return await self.expect(bytes([SID_DSC, session]), bytes([0x50, session]), step, exact=False)

    def need_dsc(self) -> None:
        if not self.profile.sessions.served:
            raise NotConfigured("the profile says this configuration does not serve 0x10 "
                                "(sessions.served: false)")

    async def to_default(self) -> None:
        """Start from the default session. A configuration that does not
        serve 0x10 has only the default session: nothing to do."""
        if self.profile.sessions.served:
            await self.enter(self.profile.sessions.default, "return to the default session")

    async def observe(self) -> str:
        """'default' or 'non-default', from the profile's session probe."""
        probe = self.profile.sessions.probe
        ex = await self.send(probe.request)
        if ex.response[: len(probe.in_default)] == probe.in_default:
            return "default"
        if ex.response[: len(probe.in_non_default)] == probe.in_non_default:
            return "non-default"
        self.fail(f"session probe {_hex(probe.request)} answered {_hex(ex.response)}: neither the "
                  f"default answer {_hex(probe.in_default)} nor the non-default answer "
                  f"{_hex(probe.in_non_default)}")
        return ""  # unreachable

    async def expect_session(self, want: str, step: str) -> None:
        got = await self.observe()
        if got != want:
            self.fail(f"{step}: the session probe shows the {got} session, expected the {want} session")


CheckFn = Callable[[Ctx], Awaitable[Optional[str]]]


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    clause: str           # the clause the check tests
    summary: str          # what that clause asks, in our words
    fn: CheckFn
    security_relevant: bool = False
    destructive: bool = False   # ends or resets the target: runs last
    # True when the check rests on our reading of a clause the KB has not
    # yet held against the standard's text (listed for review).
    reading_to_confirm: str = ""


CHECKS: List[Check] = []


def check(**meta):
    def deco(fn: CheckFn) -> CheckFn:
        CHECKS.append(Check(fn=fn, **meta))
        return fn
    return deco


# --- C3a: sessions, S3, NRC order, suppressPosRsp, functional, 0x3E --------


@check(
    id="BEH-SES-01",
    title="Session transitions",
    clause="ISO 14229-1:2026 §9.2 (DiagnosticSessionControl)",
    summary="The server enters each session it supports when asked with 0x10 and answers "
            "50 <sessionType> with its P2server_max and P2*server_max (6 bytes in all); "
            "10 01 returns it to the default session.",
)
async def _ses_01(ctx: Ctx) -> Optional[str]:
    s = ctx.profile.sessions
    ctx.need_dsc()
    ctx.need(s.non_default, "sessions.non_default")
    await ctx.to_default()
    for sess in s.non_default:
        ex = await ctx.enter(sess, f"enter session 0x{sess:02X} from default")
        if len(ex.response) != 6:
            ctx.fail(f"enter session 0x{sess:02X}: the positive response is {len(ex.response)} "
                     f"bytes ({_hex(ex.response)}), expected 6 (SID, sessionType, P2, P2*)")
        if s.probe is not None and sess == s.primary:
            await ctx.expect_session("non-default", f"after 10 {sess:02X}")
        ex = await ctx.enter(s.default, f"return to default from 0x{sess:02X}")
        if len(ex.response) != 6:
            ctx.fail(f"return to default: the positive response is {len(ex.response)} bytes "
                     f"({_hex(ex.response)}), expected 6")
        if s.probe is not None:
            await ctx.expect_session("default", f"after 10 01 from 0x{sess:02X}")
    observed = "observed with the session probe" if s.probe else "no session probe: responses only"
    return f"{len(s.non_default)} session(s) entered and left ({observed})"


@check(
    id="BEH-SES-02",
    title="S3 timeout returns to the default session",
    clause="ISO 14229-1:2026 §9.2.1 with ISO 14229-2 (S3server)",
    summary="A non-default session that receives no request for S3server ends, and the server "
            "is back in the default session. The check idles 0.9 x S3 (session must still be "
            "active), then S3 + 500 ms (session must have ended).",
    reading_to_confirm="ISO 14229-2 (S3server value and tolerance) is not in the KB's reviewed texts",
)
async def _ses_02(ctx: Ctx) -> Optional[str]:
    s = ctx.profile.sessions
    ctx.need_dsc()
    sess = ctx.need(s.primary, "sessions.non_default")
    ctx.need(s.probe, "sessions.probe")
    s3 = ctx.need(s.s3_ms, "sessions.s3_ms")
    await ctx.to_default()
    await ctx.enter(sess, f"enter session 0x{sess:02X}")
    await ctx.sleep_ms(0.9 * s3)
    await ctx.expect_session("non-default", f"after 0.9 x S3 ({0.9 * s3:.0f} ms) idle")
    await ctx.sleep_ms(s3 + 500)
    await ctx.expect_session("default", f"after S3 + 500 ms ({s3 + 500} ms) idle")
    return f"still active after {0.9 * s3:.0f} ms, ended by {s3 + 500} ms"


@check(
    id="BEH-SES-03",
    title="TesterPresent keeps a non-default session",
    clause="ISO 14229-1:2026 §9.7 (TesterPresent) with ISO 14229-2 (S3server)",
    summary="A tester keeps a non-default session active by sending TesterPresent; the "
            "session must still be active after twice S3 of nothing but 3E 00 every 0.4 x S3.",
)
async def _ses_03(ctx: Ctx) -> Optional[str]:
    s = ctx.profile.sessions
    ctx.need_dsc()
    sess = ctx.need(s.primary, "sessions.non_default")
    ctx.need(s.probe, "sessions.probe")
    s3 = ctx.need(s.s3_ms, "sessions.s3_ms")
    await ctx.to_default()
    await ctx.enter(sess, f"enter session 0x{sess:02X}")
    n = 5
    for i in range(n):
        await ctx.sleep_ms(0.4 * s3)
        await ctx.expect("3E 00", "7E 00", f"TesterPresent {i + 1}/{n}")
    await ctx.expect_session("non-default", f"after {n} x 0.4 x S3 with TesterPresent")
    return f"session held for {n * 0.4 * s3:.0f} ms by TesterPresent"


@check(
    id="BEH-NRC-01",
    title="NRC order: an unsupported service is 0x11 whatever its length",
    clause="ISO 14229-1:2026 §7.7.2 (general server response behaviour)",
    summary="Whether the SID is supported is the first check a server makes, so an unsupported "
            "service gets serviceNotSupported (0x11) and never a length NRC (0x13).",
)
async def _nrc_01(ctx: Ctx) -> Optional[str]:
    sid = ctx.need(ctx.profile.absent.sid, "absent.sid (a service it does not serve)")
    await ctx.to_default()
    await ctx.expect(bytes([sid]), bytes([0x7F, sid, NRC_SNS]), "SID alone")
    await ctx.expect(bytes([sid, 0x01, 0x02, 0x03, 0x04, 0x05]), bytes([0x7F, sid, NRC_SNS]),
                     "SID with five extra bytes")
    return None


@check(
    id="BEH-NRC-02",
    title="NRC order: not-in-this-session (0x7F) before length",
    clause="ISO 14229-1:2026 §7.7.2 (general server response behaviour)",
    summary="A service the server supports, but not in the active session, gets "
            "serviceNotSupportedInActiveSession (0x7F) before any length check: a request "
            "that is also too short still gets 0x7F.",
)
async def _nrc_02(ctx: Ctx) -> Optional[str]:
    sid = ctx.need(ctx.profile.sessions.default_refused_sid, "sessions.default_refused_sid")
    await ctx.to_default()
    await ctx.expect(bytes([sid]), bytes([0x7F, sid, NRC_SNSIAS]),
                     "the SID alone in the default session")
    return None


@check(
    id="BEH-NRC-03",
    title="NRC order in a service with a sub-function: min length, sub-function, total length",
    clause="ISO 14229-1:2026 §7.7.3 (request with SubFunction parameter)",
    summary="For a service with a sub-function the server first checks the minimum length "
            "(no sub-function byte: 0x13), then whether the sub-function is supported (0x12), "
            "and only after that the total length: an unsupported sub-function with a wrong "
            "length gets 0x12, a supported one with a wrong length gets 0x13 (the 0x10 "
            "request is exactly two bytes, §9.2.2).",
    reading_to_confirm="0x12 before the total-length 0x13 is our reading of the §7.7.3 figure",
)
async def _nrc_03(ctx: Ctx) -> Optional[str]:
    ctx.need_dsc()
    await ctx.to_default()
    await ctx.expect("10", "7F 10 13", "0x10 with no sub-function byte")
    await ctx.expect(bytes([SID_DSC, ISO_RESERVED_SESSION, 0x00]), "7F 10 12",
                     "0x10 with an ISO-reserved sessionType and one byte too many")
    d = ctx.profile.sessions.default
    await ctx.expect(bytes([SID_DSC, d, 0x00]), "7F 10 13",
                     f"10 {d:02X} (supported) with one byte too many")
    return None


@check(
    id="BEH-SPR-01",
    title="suppressPosRspMsgIndicationBit on 0x10 and 0x3E",
    clause="ISO 14229-1:2026 §7.7.3, §9.2, §9.7",
    summary="With bit 7 of the sub-function set, the server performs the request and sends no "
            "positive response; a negative response is still sent.",
)
async def _spr_01(ctx: Ctx) -> Optional[str]:
    s = ctx.profile.sessions
    ctx.need_dsc()
    await ctx.to_default()
    observed = []
    if s.primary is not None:
        await ctx.expect_silence(bytes([SID_DSC, s.primary | SPRMIB]),
                                 f"10 {s.primary | SPRMIB:02X} (enter 0x{s.primary:02X}, suppressed)")
        if s.probe is not None:
            await ctx.expect_session("non-default", "after the suppressed session change")
            observed.append("session change performed")
    await ctx.expect_silence(bytes([SID_DSC, s.default | SPRMIB]),
                             f"10 {s.default | SPRMIB:02X} (to default, suppressed)")
    if s.probe is not None:
        await ctx.expect_session("default", "after the suppressed return to default")
    await ctx.expect_silence("3E 80", "3E 80 (TesterPresent, suppressed)")
    await ctx.expect(bytes([SID_DSC, ISO_RESERVED_SESSION | SPRMIB]), "7F 10 12",
                     "10 BF (ISO-reserved sessionType with the bit set: the NRC is not suppressed)")
    return "; ".join(observed) or None


@check(
    id="BEH-SPR-02",
    title="suppressPosRspMsgIndicationBit on 0x11",
    clause="ISO 14229-1:2026 §9.3 (ECUReset), §7.7.3",
    summary="11 <resetType | 0x80> resets the server and sends no positive response. When the "
            "target keeps running, it then answers again and is back in the default session.",
    destructive=True,
)
async def _spr_02(ctx: Ctx) -> Optional[str]:
    r = ctx.need(ctx.profile.reset, "reset")
    s = ctx.profile.sessions
    await ctx.to_default()
    entered = False
    if r.returns_after_reset and s.served and s.primary is not None and s.probe is not None:
        await ctx.enter(s.primary, f"enter session 0x{s.primary:02X} before the reset")
        entered = True
    await ctx.expect_silence(bytes([SID_ECU_RESET, r.sub_function | SPRMIB]),
                             f"11 {r.sub_function | SPRMIB:02X} (reset, suppressed)")
    if not r.returns_after_reset:
        return ("no response; the profile says the target does not come back by itself, so the "
                "reset itself is not observed")
    await ctx.sleep_ms(r.recovery_ms)
    await ctx.expect("3E 00", "7E 00", "TesterPresent after the reset")
    if entered:
        await ctx.expect_session("default", "after the reset")
        return "no response; back in the default session after the reset"
    return "no response; answering again after the reset"


@check(
    id="BEH-FUN-01",
    title="Functional requests: no 0x11, 0x12, 0x31, 0x7E or 0x7F",
    clause="ISO 14229-1:2026 §7.7.1 (general definitions)",
    summary="To a functionally addressed request the server does not send the negative "
            "responses serviceNotSupported, subFunctionNotSupported, requestOutOfRange, "
            "subFunctionNotSupportedInActiveSession or serviceNotSupportedInActiveSession; it "
            "still answers what it does serve.",
)
async def _fun_01(ctx: Ctx) -> Optional[str]:
    p = ctx.profile
    ctx.need(p.addressing.functional_request_id, "addressing.functional_request_id")
    await ctx.to_default()
    await ctx.expect("3E 00", "7E 00", "functional TesterPresent (the server answers functional requests)",
                     functional=True)
    covered = []
    if p.did is not None and p.did.session in (None, p.sessions.default):
        did = p.did.id.to_bytes(2, "big")
        await ctx.expect(bytes([SID_RDBI]) + did, bytes([0x62]) + did,
                         "functional read of the profile's DID", functional=True, exact=False)
    if p.sessions.served:
        await ctx.expect_silence(bytes([SID_DSC, ISO_RESERVED_SESSION]),
                                 "functional 0x10 with an ISO-reserved sessionType (0x12)",
                                 functional=True)
        covered.append("0x12")
    if p.absent.sid is not None:
        await ctx.expect_silence(bytes([p.absent.sid]), "functional unsupported SID (0x11)", functional=True)
        covered.append("0x11")
    if p.absent.did is not None:
        await ctx.expect_silence(bytes([SID_RDBI]) + p.absent.did.to_bytes(2, "big"),
                                 "functional read of an absent DID (0x31)", functional=True)
        covered.append("0x31")
    if p.sessions.default_refused_sid is not None:
        await ctx.expect_silence(bytes([p.sessions.default_refused_sid]),
                                 "functional service not served in the default session (0x7F)",
                                 functional=True)
        covered.append("0x7F")
    return "silent for " + ", ".join(sorted(covered))


@check(
    id="BEH-TP-01",
    title="TesterPresent: zeroSubFunction only",
    clause="ISO 14229-1:2026 §9.7 (TesterPresent)",
    summary="3E 00 is answered 7E 00 exactly; any other sub-function value is "
            "subFunctionNotSupported (0x12); a request longer than two bytes is 0x13.",
)
async def _tp_01(ctx: Ctx) -> Optional[str]:
    await ctx.to_default()
    await ctx.expect("3E 00", "7E 00", "3E 00")
    await ctx.expect("3E 01", "7F 3E 12", "3E 01")
    await ctx.expect("3E 00 00", "7F 3E 13", "3E 00 with one byte too many")
    return None


# --- C3b: SecurityAccess, responsePending, timing, DTCs ---------------------

SID_SA = 0x27
SID_CLEAR_DTC = 0x14
SID_READ_DTC = 0x19
NRC_RSE = 0x24      # requestSequenceError
NRC_IK = 0x35       # invalidKey
NRC_ENOA = 0x36     # exceededNumberOfAttempts
NRC_RTDNE = 0x37    # requiredTimeDelayNotExpired
# DTC status bits that a clear leaves at 0 and at 1 (ISO 14229-1 Annex D).
_CLEARED_TO_0 = 0x2F    # testFailed, ...ThisOperationCycle, pending, confirmed, ...SinceLastClear
_CLEARED_TO_1 = 0x50    # testNotCompletedSinceLastClear, testNotCompletedThisOperationCycle


class _Security:
    """SecurityAccess steps shared by the BEH-SEC checks."""

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.sec = ctx.need(ctx.profile.security, "security")
        self.level = self.sec.level
        self._key = self.sec.load_key_function()
        self._params = self.sec.resolved_params()

    async def enter_session(self) -> None:
        """A fresh entry into the security session (re-locks it)."""
        ctx = self.ctx
        await ctx.to_default()
        if self.sec.session is not None and self.sec.session != ctx.profile.sessions.default:
            await ctx.enter(self.sec.session, f"enter session 0x{self.sec.session:02X} for SecurityAccess")

    async def locked_seed(self, step: str) -> bytes:
        """requestSeed where the check needs a locked level with no delay
        running. Anything else is a broken precondition, named as such: the
        check has not reached the behaviour it tests."""
        ex = await self.ctx.send(bytes([SID_SA, self.level]))
        r = ex.response
        if r[:2] == bytes([0x67, self.level]) and any(r[2:]):
            return r[2:]
        if r[:2] == bytes([0x67, self.level]):
            why = "the level is already unlocked and the session change before it did not lock it"
        elif r[:1] == b"\x7f" and r[2:3] in (bytes([NRC_ENOA]), bytes([NRC_RTDNE])):
            why = f"the target is still in a security-access delay ({_hex(r)})"
        else:
            why = f"requestSeed answered {_hex(r)}"
        self.ctx.fail(f"precondition not met at {step}: {why}. The check needs a locked level with "
                      f"no failed attempts: run it alone against a fresh target (its reproduce command)")
        return b""

    async def request_seed(self, step: str) -> bytes:
        ex = await self.ctx.expect(bytes([SID_SA, self.level]), bytes([0x67, self.level]), step, exact=False)
        return ex.response[2:]

    def key_for(self, seed: bytes) -> bytes:
        return bytes(self._key(self.level, seed, **self._params))

    async def send_key(self, key: bytes, want: bytes, step: str) -> Exchange:
        return await self.ctx.expect(bytes([SID_SA, self.level + 1]) + key, want, step)

    async def unlock(self, step: str) -> None:
        seed = await self.request_seed(f"{step}: requestSeed")
        if not any(seed):
            return  # already unlocked
        await self.send_key(self.key_for(seed), bytes([0x67, self.level + 1]), f"{step}: sendKey")

    async def expect_locked(self, step: str) -> None:
        seed = await self.request_seed(step)
        if not seed or not any(seed):
            self.ctx.fail(f"{step}: requestSeed answered a zero seed ({_hex(seed)}): the level is "
                          f"still unlocked, expected it locked")

    def nrc(self, sub: int, code: int) -> bytes:
        return bytes([0x7F, SID_SA, code])


@check(
    id="BEH-SEC-01",
    title="SecurityAccess: seed, key, and a zero seed once unlocked",
    clause="ISO 14229-1:2026 §9.4 (SecurityAccess)",
    summary="requestSeed on a locked level answers a non-zero seed; sendKey with the key for "
            "that seed answers 67 <level+1> and unlocks the level; requestSeed on the unlocked "
            "level answers a seed of all zeros.",
    security_relevant=True,
)
async def _sec_01(ctx: Ctx) -> Optional[str]:
    sa = _Security(ctx)
    await sa.enter_session()
    seed = await sa.locked_seed("requestSeed on the locked level")
    await sa.send_key(sa.key_for(seed), bytes([0x67, sa.level + 1]), "sendKey with the right key")
    again = await sa.request_seed("requestSeed on the unlocked level")
    if not again or any(again):
        ctx.fail(f"requestSeed on the unlocked level answered the seed {_hex(again)}, expected all zeros")
    return f"seed {len(seed)} bytes, key {len(sa.key_for(seed))} bytes, zero seed once unlocked"


@check(
    id="BEH-SEC-02",
    title="SecurityAccess: sendKey without a requestSeed is 0x24",
    clause="ISO 14229-1:2026 §9.4.4 (SecurityAccess NRCs)",
    summary="A sendKey that does not follow a requestSeed for the same level is "
            "requestSequenceError (0x24). The check takes a real seed, enters the session again "
            "(which ends the exchange), then sends the key for that old seed.",
    security_relevant=True,
    reading_to_confirm="that a session transition discards a pending seed, so the later sendKey "
                       "has no requestSeed before it",
)
async def _sec_02(ctx: Ctx) -> Optional[str]:
    sa = _Security(ctx)
    await sa.enter_session()
    seed = await sa.locked_seed("requestSeed (for a real seed and key length)")
    await sa.enter_session()
    await sa.send_key(sa.key_for(seed), sa.nrc(sa.level + 1, NRC_RSE),
                      "sendKey with no requestSeed in this session")
    return None


@check(
    id="BEH-SEC-03",
    title="SecurityAccess: a wrong key is 0x35 and leaves the level locked",
    clause="ISO 14229-1:2026 §9.4.4 (SecurityAccess NRCs)",
    summary="A sendKey with a wrong key, while attempts remain, is invalidKey (0x35), and the "
            "level stays locked. The wrong key is the right one with every bit inverted.",
    security_relevant=True,
)
async def _sec_03(ctx: Ctx) -> Optional[str]:
    sa = _Security(ctx)
    attempts = ctx.need(sa.sec.max_attempts, "security.max_attempts")
    if attempts < 2:
        raise NotApplicable(f"security.max_attempts is {attempts}: the first wrong key already "
                            f"exceeds the limit (BEH-SEC-04 checks that)")
    await sa.enter_session()
    seed = await sa.locked_seed("requestSeed")
    wrong = bytes(b ^ 0xFF for b in sa.key_for(seed))
    await sa.send_key(wrong, sa.nrc(sa.level + 1, NRC_IK), "sendKey with a wrong key")
    await sa.expect_locked("requestSeed after the wrong key")
    # Leave the attempt counter as found: a successful unlock resets it.
    await sa.unlock("unlock to reset the attempt count")
    return None


@check(
    id="BEH-SEC-04",
    title="SecurityAccess: lockout after the allowed attempts, 0x37 during the delay",
    clause="ISO 14229-1:2026 §9.4 and Annex I (SecurityAccess state chart)",
    summary="Starting locked with no failed attempts, the wrong key that reaches the allowed "
            "number of attempts is exceededNumberOfAttempts (0x36) and the ones before it "
            "invalidKey (0x35); a requestSeed during the delay that follows is "
            "requiredTimeDelayNotExpired (0x37); after the delay the level can be unlocked again.",
    security_relevant=True,
    reading_to_confirm="0x36 on the attempt that reaches the limit (not the one after it), and 0x37 "
                       "(not 0x36) for a requestSeed during the delay",
)
async def _sec_04(ctx: Ctx) -> Optional[str]:
    sa = _Security(ctx)
    attempts = ctx.need(sa.sec.max_attempts, "security.max_attempts")
    delay = ctx.need(sa.sec.delay_ms, "security.delay_ms")
    await sa.enter_session()
    for i in range(1, attempts + 1):
        if i == 1:
            seed = await sa.locked_seed("requestSeed before wrong key 1")
        else:
            seed = await sa.request_seed(f"requestSeed before wrong key {i}/{attempts}")
        wrong = bytes(b ^ 0xFF for b in sa.key_for(seed))
        code = NRC_ENOA if i == attempts else NRC_IK
        await sa.send_key(wrong, sa.nrc(sa.level + 1, code), f"wrong key {i}/{attempts}")
    await ctx.expect(bytes([SID_SA, sa.level]), sa.nrc(sa.level, NRC_RTDNE), "requestSeed during the delay")
    await ctx.sleep_ms(delay + 500)
    await sa.enter_session()
    await sa.unlock(f"unlock after the delay ({delay} ms + 500 ms)")
    return f"locked out after {attempts} wrong key(s), unlocked again after {delay} ms"


@check(
    id="BEH-SEC-05",
    title="SecurityAccess: a session change locks the level again",
    clause="ISO 14229-1:2026 §9.2.1 (DiagnosticSessionControl)",
    summary="Every accepted session transition, including re-entering the active non-default "
            "session and a round trip through the default session, leaves security locked.",
    security_relevant=True,
)
async def _sec_05(ctx: Ctx) -> Optional[str]:
    sa = _Security(ctx)
    ctx.need_dsc()
    s = ctx.profile.sessions
    target = sa.sec.session if sa.sec.session not in (None, s.default) else s.primary
    ctx.need(target, "a non-default session (security.session or sessions.non_default)")
    await sa.enter_session()
    seed = await sa.locked_seed("requestSeed before the unlock")
    await sa.send_key(sa.key_for(seed), bytes([0x67, sa.level + 1]), "sendKey (unlock)")
    await ctx.enter(target, f"10 {target:02X} (enter or re-enter a non-default session)")
    await sa.expect_locked(f"requestSeed after 10 {target:02X}")
    if sa.sec.session in (None, s.default):
        return None
    await sa.unlock("unlock again")
    await ctx.to_default()
    await ctx.enter(target, f"back to 0x{target:02X} through the default session")
    await sa.expect_locked("requestSeed after the round trip through default")
    return None


@check(
    id="BEH-PND-01",
    title="responsePending (0x78): first within P2, each next within P2*",
    clause="ISO 14229-1:2026 Annex A (NRC 0x78) with ISO 14229-2 (P2server, P2*server)",
    summary="A server that cannot answer within P2server sends 7F <SID> 78 within P2server, "
            "repeats it before each P2*server runs out, then sends the final response.",
    reading_to_confirm="ISO 14229-2 (P2server / P2*server semantics) is not in the KB's reviewed texts",
)
async def _pnd_01(ctx: Ctx) -> Optional[str]:
    p = ctx.profile
    pend = ctx.need(p.pending, "pending (a request this configuration answers with 0x78)")
    p2 = ctx.need(p.timing.p2_ms, "timing.p2_ms")
    p2s = ctx.need(p.timing.p2_star_ms, "timing.p2_star_ms")
    tol = p.timing.tolerance_ms
    await ctx.to_default()
    if pend.session is not None and pend.session != p.sessions.default:
        await ctx.enter(pend.session, f"enter session 0x{pend.session:02X}")
    ex = await ctx.send(pend.request, timeout_ms=p2s + 1000)
    if ex.response[: len(pend.final_response)] != pend.final_response:
        ctx.fail(f"final response: sent {_hex(ex.request)}, expected (prefix) "
                 f"{_hex(pend.final_response)}, got {_hex(ex.response)}")
    if ex.pending_count == 0:
        ctx.fail(f"no 7F {ex.request[0]:02X} 78 before the final response (the profile declares this "
                 f"request as answered with responsePending)")
    gaps = ex.pending_gaps_ms
    ctx.transcript.append("          gaps (ms): " + ", ".join(f"{g:.1f}" for g in gaps))
    if gaps[0] > p2 + tol:
        ctx.fail(f"the first 0x78 came {gaps[0]:.1f} ms after the request, more than P2server "
                 f"{p2} ms (+{tol} ms tolerance)")
    for i, g in enumerate(gaps[1:], start=1):
        if g > p2s + tol:
            ctx.fail(f"gap {i} after a 0x78 was {g:.1f} ms, more than P2*server {p2s} ms "
                     f"(+{tol} ms tolerance)")
    return f"{ex.pending_count} x 0x78; first after {gaps[0]:.1f} ms, longest later gap {max(gaps[1:]):.1f} ms"


@check(
    id="BEH-TIM-01",
    title="P2server_max and P2*server_max in the 0x10 response",
    clause="ISO 14229-1:2026 §9.2.3 (DiagnosticSessionControl positive response)",
    summary="The 0x10 positive response carries P2server_max (2 bytes, 1 ms resolution) and "
            "P2*server_max (2 bytes, 10 ms resolution) for the session entered; they must be "
            "the values the configuration declares.",
)
async def _tim_01(ctx: Ctx) -> Optional[str]:
    p = ctx.profile
    ctx.need_dsc()
    p2 = ctx.need(p.timing.p2_ms, "timing.p2_ms")
    p2s = ctx.need(p.timing.p2_star_ms, "timing.p2_star_ms")
    want = p2.to_bytes(2, "big") + (p2s // 10).to_bytes(2, "big")
    await ctx.to_default()
    for sess in [p.sessions.default] + list(p.sessions.non_default):
        ex = await ctx.enter(sess, f"10 {sess:02X}")
        if ex.response[2:6] != want:
            got = ex.response[2:6]
            dec = (f"P2 {int.from_bytes(got[0:2], 'big')} ms, P2* {int.from_bytes(got[2:4], 'big') * 10} ms"
                   if len(got) == 4 else "too short")
            ctx.fail(f"session 0x{sess:02X}: the response carries {_hex(got)} ({dec}), expected "
                     f"{_hex(want)} (P2 {p2} ms, P2* {p2s} ms)")
    await ctx.to_default()
    return f"P2 {p2} ms, P2* {p2s} ms in {1 + len(p.sessions.non_default)} session(s)"


async def _read_dtcs(ctx: Ctx, mask: int, step: str) -> Tuple[int, List[Tuple[int, int]]]:
    """19 02 <mask> -> (availability mask, [(dtc, status)])."""
    ex = await ctx.expect(bytes([SID_READ_DTC, 0x02, mask]), "59 02", step, exact=False)
    r = ex.response
    if len(r) < 3 or (len(r) - 3) % 4:
        ctx.fail(f"{step}: response {_hex(r)} is not 59 02 <availability mask> followed by "
                 f"4-byte DTC records")
    return r[2], [(int.from_bytes(r[i:i + 3], "big"), r[i + 3]) for i in range(3, len(r), 4)]


async def _count_dtcs(ctx: Ctx, mask: int, step: str) -> Tuple[int, int]:
    ex = await ctx.expect(bytes([SID_READ_DTC, 0x01, mask]), "59 01", step, exact=False)
    r = ex.response
    if len(r) != 6:
        ctx.fail(f"{step}: response {_hex(r)} is {len(r)} bytes, expected 6 (59 01, availability "
                 f"mask, DTC format, 2-byte count)")
    return r[2], int.from_bytes(r[4:6], "big")


@check(
    id="BEH-DTC-01",
    title="0x19 01 and 0x19 02 agree, and report the availability mask",
    clause="ISO 14229-1:2026 §11.3 (ReadDTCInformation 0x01, 0x02)",
    summary="reportNumberOfDTCByStatusMask counts exactly the DTCs reportDTCByStatusMask lists for "
            "the same mask; both carry the same DTCStatusAvailabilityMask (the declared one, if "
            "the profile declares it); a mask of 0x00 matches no DTC.",
)
async def _dtc_01(ctx: Ctx) -> Optional[str]:
    d = ctx.need(ctx.profile.dtcs, "dtcs")
    await ctx.to_default()
    seen = []
    for mask in (0xFF, 0x00):
        sam1, count = await _count_dtcs(ctx, mask, f"19 01 {mask:02X}")
        sam2, records = await _read_dtcs(ctx, mask, f"19 02 {mask:02X}")
        if sam1 != sam2:
            ctx.fail(f"mask {mask:02X}: 19 01 reports availability mask {sam1:02X}, 19 02 reports {sam2:02X}")
        if d.availability_mask is not None and sam1 != d.availability_mask:
            ctx.fail(f"availability mask {sam1:02X}, the profile declares {d.availability_mask:02X}")
        if count != len(records):
            ctx.fail(f"mask {mask:02X}: 19 01 counts {count} DTC(s), 19 02 lists {len(records)}")
        if mask == 0x00 and count:
            ctx.fail(f"mask 00 matched {count} DTC(s), expected none")
        seen.append(count)
    return f"{seen[0]} DTC(s) match mask FF; availability mask {sam1:02X}"


@check(
    id="BEH-DTC-02",
    title="0x19 02 lists exactly the DTCs the status mask selects",
    clause="ISO 14229-1:2026 §11.3 (ReadDTCInformation 0x02) and Annex D (DTC status)",
    summary="For each status bit as the mask, every DTC listed has that bit set; no status "
            "reports a bit outside the availability mask; the DTCs listed for 0xFF are exactly "
            "those listed for some single bit; every DTC listed is one the profile declares.",
)
async def _dtc_02(ctx: Ctx) -> Optional[str]:
    d = ctx.need(ctx.profile.dtcs, "dtcs")
    await ctx.to_default()
    sam, all_records = await _read_dtcs(ctx, 0xFF, "19 02 FF")
    union = set()
    for bit in range(8):
        mask = 1 << bit
        _, records = await _read_dtcs(ctx, mask, f"19 02 {mask:02X}")
        for code, st in records:
            if not st & mask & sam:
                ctx.fail(f"mask {mask:02X} listed DTC {code:06X} with status {st:02X}, which does "
                         f"not have that bit")
            union.add(code)
    for code, st in all_records:
        if st & ~sam & 0xFF:
            ctx.fail(f"DTC {code:06X} reports status {st:02X}, with bits outside the availability "
                     f"mask {sam:02X}")
        if d.codes and code not in d.codes:
            ctx.fail(f"DTC {code:06X} is listed but the profile does not declare it")
    full = {c for c, _ in all_records}
    if full != union:
        ctx.fail(f"mask FF lists {sorted(f'{c:06X}' for c in full)}; the single-bit masks together "
                 f"list {sorted(f'{c:06X}' for c in union)}")
    return f"{len(all_records)} DTC(s) with a status bit set"


@check(
    id="BEH-DTC-03",
    title="0x14 FFFFFF, then 0x19: every DTC's status as after a clear",
    clause="ISO 14229-1:2026 §11.2 (ClearDiagnosticInformation) and Annex D (DTC status bits)",
    summary="Clearing all groups answers 54; afterwards every DTC has testFailed, "
            "testFailedThisOperationCycle, pendingDTC, confirmedDTC and testFailedSinceLastClear "
            "at 0, and testNotCompletedSinceLastClear and testNotCompletedThisOperationCycle at 1 "
            "(where the availability mask has those bits). DTCs the profile lists as retested at "
            "once are left out.",
    reading_to_confirm="the status after a clear (0x50 masked by the availability mask) rests on "
                       "Annex D as read for EDS#462",
)
async def _dtc_03(ctx: Ctx) -> Optional[str]:
    d = ctx.need(ctx.profile.dtcs, "dtcs")
    ctx.need(d.codes, "dtcs.codes")
    await ctx.to_default()
    if d.clear_session is not None and d.clear_session != ctx.profile.sessions.default:
        await ctx.enter(d.clear_session, f"enter session 0x{d.clear_session:02X} for 0x14")
    await ctx.expect("14 FF FF FF", "54", "14 FF FF FF (clear all groups)")
    sam, records = await _read_dtcs(ctx, 0xFF, "19 02 FF after the clear")
    status = dict(records)
    want = _CLEARED_TO_1 & sam
    checked = 0
    for code in d.codes:
        if code in d.retested_after_clear:
            continue
        st = status.get(code, 0x00)
        if st & _CLEARED_TO_0:
            ctx.fail(f"DTC {code:06X} has status {st:02X} after the clear: bits {st & _CLEARED_TO_0:02X} "
                     f"should be 0")
        if st != want:
            ctx.fail(f"DTC {code:06X} has status {st:02X} after the clear, expected {want:02X} "
                     f"(0x50 masked by the availability mask {sam:02X})")
        checked += 1
    return f"{checked} DTC(s) at status {want:02X} after the clear"


# ---------------------------------------------------------------------------
# Runner and report
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    check_id: str
    title: str
    clause: str
    outcome: str
    detail: str
    security_relevant: bool = False
    command: str = ""
    transcript: List[str] = field(default_factory=list)
    duration_s: float = 0.0


@dataclass
class BehaviourReport:
    profile_label: str
    results: List[CheckResult] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        return sum(1 for r in self.results if r.outcome == outcome)

    def failed(self, *, private: bool) -> int:
        return sum(1 for r in self.results
                   if r.outcome == FAIL and (private or not r.security_relevant))


def check_by_id(check_id: str) -> Check:
    for c in CHECKS:
        if c.id == check_id:
            return c
    raise KeyError(f"no behaviour check {check_id!r}; known: {', '.join(c.id for c in CHECKS)}")


def ordered(checks: Sequence[Check]) -> List[Check]:
    """Destructive checks (a reset may end the target) run last."""
    return [c for c in checks if not c.destructive] + [c for c in checks if c.destructive]


async def run_behaviour_suite(
    link: Link,
    profile: Profile,
    *,
    check_ids: Optional[Sequence[str]] = None,
    command: Optional[Callable[[str], str]] = None,
) -> BehaviourReport:
    selected = [check_by_id(i) for i in check_ids] if check_ids else list(CHECKS)
    report = BehaviourReport(profile_label=profile.label)
    for c in ordered(selected):
        ctx = Ctx(link, profile)
        t0 = time.monotonic()
        if c.id in profile.not_applicable:
            outcome, detail = NOT_APPLICABLE, profile.not_applicable[c.id]
        else:
            try:
                detail = await c.fn(ctx) or "OK"
                outcome = PASS
            except NotConfigured as exc:
                outcome, detail = NOT_CONFIGURED, str(exc)
            except NotApplicable as exc:
                outcome, detail = NOT_APPLICABLE, str(exc)
            except CheckFailed as exc:
                outcome, detail = FAIL, str(exc)
            except Exception as exc:  # noqa: BLE001 -- report, never crash the suite
                outcome, detail = FAIL, f"exception: {exc!r}"
        report.results.append(CheckResult(
            check_id=c.id, title=c.title, clause=c.clause, outcome=outcome, detail=detail,
            security_relevant=c.security_relevant,
            command=command(c.id) if command else "",
            transcript=list(ctx.transcript),
            duration_s=time.monotonic() - t0,
        ))
    return report


def shown_outcome(r: CheckResult, *, private: bool) -> str:
    """A security-relevant pass or fail is shown only in a private report."""
    if r.security_relevant and not private and r.outcome in (PASS, FAIL):
        return WITHHELD
    return r.outcome


def format_report(report: BehaviourReport, *, private: bool = False, verbose: bool = False) -> str:
    lines = [f"behaviour: {report.profile_label}"]
    for r in report.results:
        shown = shown_outcome(r, private=private)
        lines.append(f"  [{shown.upper()}] {r.check_id} {r.title}")
        lines.append(f"         clause: {r.clause}")
        if shown == WITHHELD:
            lines.append("         security-relevant: result withheld from this output. Rerun with "
                         "--private and keep that output out of public logs.")
        elif r.outcome != PASS or verbose:
            lines.append(f"         {r.detail}")
        if r.outcome == FAIL and shown != WITHHELD or (verbose and shown != WITHHELD):
            for t in r.transcript:
                lines.append(f"           {t}")
        if r.command and r.outcome == FAIL and shown != WITHHELD:
            lines.append(f"         reproduce: {r.command}")
    withheld = sum(1 for r in report.results if shown_outcome(r, private=private) == WITHHELD)
    summary = (f"behaviour: {sum(1 for r in report.results if shown_outcome(r, private=private) == PASS)} pass, "
               f"{report.failed(private=private)} fail, {report.count(NOT_CONFIGURED)} not configured, "
               f"{report.count(NOT_APPLICABLE)} not applicable")
    if withheld:
        summary += f", {withheld} withheld (security-relevant)"
    lines.append(summary + f" (of {len(report.results)})")
    return "\n".join(lines)


def report_as_dict(report: BehaviourReport, *, private: bool = False) -> Dict:
    out = {"profile": report.profile_label, "results": []}
    for r in report.results:
        shown = shown_outcome(r, private=private)
        item = {"check": r.check_id, "title": r.title, "clause": r.clause, "outcome": shown}
        if shown != WITHHELD:
            item.update(detail=r.detail, command=r.command, transcript=r.transcript)
        out["results"].append(item)
    return out
