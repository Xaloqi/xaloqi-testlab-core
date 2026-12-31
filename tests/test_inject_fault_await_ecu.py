# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
tests/test_inject_fault_await_ecu.py — the `inject_fault` and `await_ecu`
actions (TestLab#188).

FaultyEcu is a CanBus with an ECU behind it: it goes silent when its fault
routine is started and answers again after `down_s`. Every request and answer
is a single frame.
"""
from __future__ import annotations

import asyncio
import time
from typing import List, Optional, Tuple

import pytest

from xaloqi.runner import (
    ACTION_STEP_KEYS, VALID_ACTIONS, CampaignExecutor, validate_job_schema,
)
from xaloqi.tester import UdsTester
from xaloqi.tester.transport.base import CanBus

REQ_ID, RSP_ID = 0x7E0, 0x7E8
INJECT = {"action": "inject_fault", "routine": "0xFDF0", "class": "0x04"}


class FaultyEcu(CanBus):
    """How `routine` answers 31 01 FD F0 <class>:

      fault     no answer, and the ECU is down for `down_s` seconds
      pending   7F 31 78, then the same
      done      71 01 FD F0, no fault (the hook does nothing)
      unknown   7F 31 31, no fault (a build without the hook)
    """

    def __init__(self, routine: str = "fault", down_s: float = 0.25,
                 boot_nrc: Optional[int] = None, boot_error: Optional[Exception] = None) -> None:
        self.routine, self.down_s = routine, down_s
        self.boot_nrc, self.boot_error = boot_nrc, boot_error
        self.up_at = 0.0
        self.requests: List[bytes] = []
        self._rx: asyncio.Queue = asyncio.Queue()

    def _answer(self, *pdu: int) -> None:
        self._rx.put_nowait((RSP_ID, bytes([len(pdu), *pdu]).ljust(8, b"\0")))

    async def send(self, arbitration_id: int, data: bytes) -> None:
        pdu = bytes(data[1:1 + (data[0] & 0x0F)])
        self.requests.append(pdu)
        if time.monotonic() < self.up_at:
            if self.boot_error is not None:
                raise self.boot_error
            if self.boot_nrc is not None:
                self._answer(0x7F, pdu[0], self.boot_nrc)
            return
        if pdu == b"\x3E\x00":
            self._answer(0x7E, 0x00)
        elif pdu[:4] == b"\x31\x01\xFD\xF0":
            if self.routine == "done":
                self._answer(0x71, 0x01, 0xFD, 0xF0)
            elif self.routine == "unknown":
                self._answer(0x7F, 0x31, 0x31)
            else:
                if self.routine == "pending":
                    self._answer(0x7F, 0x31, 0x78)
                self.up_at = time.monotonic() + self.down_s

    async def recv(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        try:
            return await asyncio.wait_for(self._rx.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def close(self) -> None:
        pass


def run(steps, ecu=None, others=None, on_failure="continue"):
    """Execute `steps`; returns (JobResult, executor)."""
    config = {"jobs": {"j": {"on_failure": on_failure, "steps": steps}}}
    assert validate_job_schema("j", config["jobs"]["j"]) == []

    async def go():
        def tester(bus):
            return UdsTester(bus, rx_id=RSP_ID, tx_id=REQ_ID, timeout=0.05,
                             p2_star_timeout=0.1, keepalive=False)
        async with tester(ecu or FaultyEcu()) as t:
            testers = {}
            for name, bus in (others or {}).items():
                testers[name] = await tester(bus).__aenter__()
            ex = CampaignExecutor(config, "test", t, testers=testers)
            return await ex.execute_job("j"), ex

    return asyncio.run(go())


# ── inject_fault ─────────────────────────────────────────────────────────────

def test_inject_fault_passes_on_silence():
    ecu = FaultyEcu("fault")
    res, _ = run([INJECT], ecu)
    step = res.steps[0]
    assert step.success, step.error
    assert ecu.requests == [bytes.fromhex("31 01 FD F0 04")]
    assert step.request_pdu == "3101FDF004" and step.response_pdu is None
    assert step.params == {"routine": "0xFDF0", "class": "0x04"}


def test_inject_fault_passes_on_a_pending_response_that_never_completes():
    res, _ = run([INJECT], FaultyEcu("pending"))
    assert res.steps[0].success, res.steps[0].error


def test_inject_fault_fails_on_a_positive_response():
    res, _ = run([INJECT], FaultyEcu("done"))
    step = res.steps[0]
    assert not step.success and "71 01 FD F0" in step.error and "did not fault" in step.error
    assert step.response_pdu == "7101FDF0"


def test_inject_fault_fails_on_a_negative_response():
    res, _ = run([INJECT], FaultyEcu("unknown"))
    step = res.steps[0]
    assert not step.success and step.nrc == 0x31


def test_inject_fault_expect_nrc():
    """A refusal can be tested on purpose; silence is then the failure."""
    step = dict(INJECT, expect_nrc="0x31")
    assert run([step], FaultyEcu("unknown"))[0].success
    assert not run([step], FaultyEcu("fault"))[0].success


def test_inject_fault_takes_yaml_integers():
    ecu = FaultyEcu("fault")
    run([{"action": "inject_fault", "routine": 0xFDF0, "class": 4}], ecu)
    assert ecu.requests == [bytes.fromhex("31 01 FD F0 04")]


# ── await_ecu ────────────────────────────────────────────────────────────────

def test_await_ecu_measures_from_the_injection():
    """Down for 250 ms, of which inject_fault itself waits 50 ms."""
    res, ex = run([INJECT, {"action": "await_ecu", "timeout_ms": 2000, "poll_ms": 20,
                            "save_as": "t"}], FaultyEcu("fault", down_s=0.25))
    assert res.success, [s.error for s in res.steps]
    p = res.steps[1].params
    assert p["measured_from"] == "inject_fault"
    assert 250 <= p["recovery_ms"] < 600, p
    assert res.steps[1].duration_ms < p["recovery_ms"]
    assert p["polls"] > 1
    assert len(ex.variables["t"]) == 4
    assert abs(int.from_bytes(ex.variables["t"], "big") - p["recovery_ms"]) <= 1


def test_await_ecu_without_a_fault_measures_from_the_step():
    res, _ = run([{"action": "await_ecu"}])
    p = res.steps[0].params
    assert res.success and p["measured_from"] == "await_ecu" and p["polls"] == 1
    assert p["recovery_ms"] < 100


def test_await_ecu_uses_an_injection_once():
    res, _ = run([INJECT, {"action": "await_ecu", "poll_ms": 20}, {"action": "await_ecu"}])
    assert [s.params.get("measured_from") for s in res.steps[1:]] == ["inject_fault", "await_ecu"]


def test_await_ecu_times_out():
    t0 = time.monotonic()
    res, ex = run([INJECT, {"action": "await_ecu", "timeout_ms": 200, "poll_ms": 20,
                            "save_as": "t"}], FaultyEcu("fault", down_s=60))
    step = res.steps[1]
    assert not step.success and "200 ms" in step.error and "last: no answer" in step.error
    assert "recovery_ms" not in step.params and "t" not in ex.variables
    assert time.monotonic() - t0 < 1.5


@pytest.mark.parametrize("ecu, seen", [
    (dict(boot_nrc=0x21), "NRC 0x21"),
    (dict(boot_error=ConnectionResetError("gone")), "ConnectionResetError"),
], ids=["negative response", "transport error"])
def test_await_ecu_goes_on_while_the_ecu_boots(ecu, seen):
    """Neither is a positive answer; neither ends the wait, nor is polled in a tight loop."""
    bus = FaultyEcu("fault", down_s=0.25, **ecu)
    res, _ = run([INJECT, {"action": "await_ecu", "timeout_ms": 2000, "poll_ms": 50}], bus)
    assert res.success, res.steps[1].error
    assert res.steps[1].params["polls"] <= 8
    bus = FaultyEcu("fault", down_s=60, **ecu)
    res, _ = run([INJECT, {"action": "await_ecu", "timeout_ms": 200, "poll_ms": 50}], bus)
    assert not res.success and seen in res.steps[1].error


def test_await_ecu_timeout_holds_against_a_pending_answer():
    """7F 3E 78 makes the tester wait P2* (100 ms here), but not past timeout_ms."""
    t0 = time.monotonic()
    res, _ = run([INJECT, {"action": "await_ecu", "timeout_ms": 70, "poll_ms": 20}],
                 FaultyEcu("fault", down_s=60, boot_nrc=0x78))
    assert not res.success and res.steps[1].duration_ms < 95, res.steps[1].duration_ms
    assert time.monotonic() - t0 < 1.5


def test_one_ecu_down_while_the_others_answer():
    """Workspace steps: each ECU has its own injection time."""
    j1, j2 = FaultyEcu(), FaultyEcu("fault", down_s=0.3)
    res, _ = run([dict(INJECT, ecu="j2"),
                  {"action": "tester_present", "ecu": "j1"},
                  {"action": "await_ecu", "ecu": "j1"},
                  {"action": "await_ecu", "ecu": "j2", "poll_ms": 20}],
                 others={"j1": j1, "j2": j2})
    assert res.success, [s.error for s in res.steps]
    assert res.steps[2].params["measured_from"] == "await_ecu"
    assert res.steps[3].params["measured_from"] == "inject_fault"
    assert res.steps[3].params["recovery_ms"] >= 300


# ── schema ───────────────────────────────────────────────────────────────────

def test_registered():
    assert {"inject_fault", "await_ecu"} <= VALID_ACTIONS
    assert ACTION_STEP_KEYS["inject_fault"] == {"routine", "class"}
    assert ACTION_STEP_KEYS["await_ecu"] == {"timeout_ms", "poll_ms", "save_as"}


@pytest.mark.parametrize("step, says", [
    ({"action": "inject_fault", "class": 4}, "'routine' must be"),
    ({"action": "inject_fault", "routine": "0xFDF0"}, "'class' must be"),
    (dict(INJECT, routine="0x1FDF0"), "'routine' must be"),
    ({**INJECT, "class": "panic"}, "'class' must be"),
    ({**INJECT, "class": 256}, "'class' must be"),
    (dict(INJECT, clas=4), "Did you mean 'class'?"),
    ({"action": "await_ecu", "timeout_ms": 0}, "'timeout_ms' must be"),
    ({"action": "await_ecu", "poll_ms": "fast"}, "'poll_ms' must be"),
    ({"action": "await_ecu", "save_as": ""}, "'save_as' must be"),
    ({"action": "await_ecu", "timeout": 5}, "Did you mean 'timeout_ms'?"),
])
def test_schema_errors(step, says):
    errors = validate_job_schema("j", {"steps": [step]})
    assert len(errors) == 1 and says in errors[0], errors
