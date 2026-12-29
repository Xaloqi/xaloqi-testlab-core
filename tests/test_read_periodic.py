# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Q09 (TestLab#169): the `read_periodic` action, SID 0x2A end to end.

The simulator answers 0x2A and, since this change, sends the periodic
messages: UUDT ``[pDID, data...]`` on `can.periodic_tx_can_id`, no PCI byte,
no 0x6A, the first at the next tick after the positive response. The tester's
``read_periodic`` starts, collects for a window and stops under one hold of the
bus lock; the runner step asserts count, interval and payload on what came.

Timing assertions use the simulated clock where they can (periodic_due with an
explicit `now`); the ones that go through the bus use generous bounds, because
a loaded CI runner is slower than the 10 ms fast rate.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from xaloqi import sim
from xaloqi.runner import CampaignExecutor, ACTION_STEP_KEYS, validate_job_schema
from xaloqi.tester import NrcError, PeriodicRate, UdsTester, VirtualBus

FIX = Path(__file__).parent / "fixtures"
ROBOT_YAML = FIX / "robot_joint_controller_ecu_diagnostics_config.yaml"
PERIODIC_ID = 0x5E8
RX, TX = 0x7E8, 0x7DF


def _model(**kw) -> sim.EcuModel:
    m = sim.EcuModel.from_config(ROBOT_YAML)
    for k, v in kw.items():
        setattr(m, k, v)
    return m


class Harness:
    """A simulator on one end of a VirtualBus, a tester on the other."""

    def __init__(self, model, config=None):
        self.model = model
        self.config = config if config is not None else {"can": {"periodic_tx_can_id": "0x5E8"}}

    async def __aenter__(self):
        tbus, ebus = VirtualBus.pair("periodic")
        self.state = sim.EcuState(self.model)
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(
            sim.run_on_bus(ebus, {"state": self.state}, self.stop, RX))
        self.tester = UdsTester(tbus, rx_id=RX, tx_id=TX, keepalive=False)
        await self.tester.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.tester.__aexit__(*exc)
        self.stop.set()
        await self.task

    async def extended(self):
        await self.tester.session(2 + 1)

    def executor(self):
        return CampaignExecutor(self.config, "t.yaml", self.tester, False)


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------

def _state(model=None, session=0x03):
    t = [100.0]
    st = sim.EcuState(model or _model(), clock=lambda: t[0])
    st.session = session
    return st, t


def test_model_reads_periodic_can_id_from_config():
    assert _model().periodic_can_id == PERIODIC_ID


def test_periodic_due_follows_the_mode_and_sends_the_first_at_once():
    st, t = _state()
    assert sim.handle_request(bytes([0x2A, 0x03, 0x00]), st, False) == b"\x6A"
    assert sim.periodic_due(st) == [bytes([0x00, 0, 0, 0, 0])]   # at once, pDID + int32
    assert sim.periodic_due(st) == []                            # not twice in one tick
    t[0] += 0.0099
    assert sim.periodic_due(st) == []
    t[0] += 0.0002
    assert len(sim.periodic_due(st)) == 1                        # 10 ms later
    t[0] += 5.0                                                  # far behind: one, not a burst
    assert len(sim.periodic_due(st)) == 1 and sim.periodic_due(st) == []


@pytest.mark.parametrize("mode,period", [(1, 1.0), (2, 0.1), (3, 0.01)])
def test_mode_sets_the_interval(mode, period):
    st, t = _state()
    sim.handle_request(bytes([0x2A, mode, 0x00]), st, False)
    sim.periodic_due(st)
    t[0] += period * 0.95
    assert sim.periodic_due(st) == []
    t[0] += period * 0.1
    assert len(sim.periodic_due(st)) == 1


def test_resubscribe_changes_the_rate_in_place():
    st, t = _state()
    sim.handle_request(bytes([0x2A, 0x01, 0x00]), st, False)
    sim.handle_request(bytes([0x2A, 0x03, 0x00]), st, False)
    assert list(st.periodic) == [0] and st.periodic[0][0] == 0.01


def test_stop_one_stop_all_and_default_session_cancel():
    st, _ = _state()
    sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False)
    sim.handle_request(bytes([0x2A, 0x04, 0x00]), st, False)
    assert st.periodic == {}
    sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False)
    assert sim.handle_request(bytes([0x2A, 0x04]), st, False) == b"\x6A" and st.periodic == {}
    sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False)
    sim.handle_request(bytes([0x10, 0x01]), st, False)
    assert st.periodic == {}
    sim.handle_request(bytes([0x10, 0x03]), st, False)
    sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False)
    sim.handle_request(bytes([0x11, 0x01]), st, False)           # ECUReset
    assert st.periodic == {}


def test_refusals():
    st, _ = _state(session=0x01)
    assert sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False) == b"\x7F\x2A\x7F"
    st, _ = _state()
    assert sim.handle_request(bytes([0x2A, 0x02, 0x55]), st, False) == b"\x7F\x2A\x31"
    assert st.periodic == {}
    # No periodic CAN ID in the config: nothing to send on, as on the stack (EDS#546)
    st, _ = _state(_model(periodic_can_id=None))
    assert sim.handle_request(bytes([0x2A, 0x02, 0x00]), st, False) == b"\x7F\x2A\x22"
    assert st.periodic == {}


# ---------------------------------------------------------------------------
# Tester.read_periodic through a VirtualBus
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_read_periodic_collects_stops_and_leaves_the_bus_usable():
    async with Harness(_model()) as h:
        await h.extended()
        r = await h.tester.read_periodic(PeriodicRate.FAST, [0xF200], 0.4, PERIODIC_ID)
        assert r.raw == b"\x6A" and r.pids == (0,) and r.rate == 3
        assert 10 <= r.count <= 45, r.count            # 10 ms for 0.4 s, loaded CI allowed
        assert all(f.pid == 0 and f.data == bytes(4) for f in r.frames)
        assert r.frames[0].t < 0.05                    # the first follows the 6A at once
        assert 3 <= sorted(r.intervals_ms())[len(r.frames) // 2] <= 30
        assert h.state.periodic == {}                  # stopSending was sent
        # and the request path still works after the collection
        assert (await h.tester.read_did(0xF190)).raw[0] == 0x62


@pytest.mark.asyncio
async def test_read_periodic_accepts_low_byte_and_rate_number():
    async with Harness(_model()) as h:
        await h.extended()
        r = await h.tester.read_periodic(2, [0x00], 0.25, PERIODIC_ID)
        assert 2 <= r.count <= 4 and r.rate == 2


@pytest.mark.asyncio
async def test_read_periodic_other_can_id_sees_nothing():
    async with Harness(_model()) as h:
        await h.extended()
        r = await h.tester.read_periodic(PeriodicRate.FAST, [0], 0.15, 0x5E9)
        assert r.count == 0


@pytest.mark.asyncio
async def test_read_periodic_nrc_raises_and_subscribes_nothing():
    async with Harness(_model()) as h:
        with pytest.raises(NrcError) as e:               # default session
            await h.tester.read_periodic(PeriodicRate.SLOW, [0], 0.1, PERIODIC_ID)
        assert e.value.nrc == 0x7F
        await h.extended()
        with pytest.raises(NrcError) as e:
            await h.tester.read_periodic(PeriodicRate.SLOW, [0x55], 0.1, PERIODIC_ID)
        assert e.value.nrc == 0x31 and h.state.periodic == {}


@pytest.mark.asyncio
async def test_read_periodic_bad_arguments():
    async with Harness(_model()) as h:
        for args in (([0xF200], 0), ([], 1), ([0x1234], 1)):
            with pytest.raises(ValueError):
                await h.tester.read_periodic(PeriodicRate.SLOW, args[0], args[1], PERIODIC_ID)
        with pytest.raises(ValueError):
            await h.tester.read_periodic(9, [0], 1, PERIODIC_ID)


# ---------------------------------------------------------------------------
# The campaign step
# ---------------------------------------------------------------------------

def _step(**kw):
    return {"action": "read_periodic", "rate": "fast", "dids": ["0xF200"],
            "window_ms": 400, **kw}


async def _run(h, step):
    await h.extended()
    return await h.executor()._execute_step(step, 0)


@pytest.mark.asyncio
async def test_step_passes_with_count_interval_and_payload_assertions():
    async with Harness(_model()) as h:
        res = await _run(h, _step(min_count=10, max_count=45, interval_ms=10, tolerance_pct=200,
                                  payload_length=4, payload_min=-90000, payload_max=90000,
                                  payload_signed=True))
        assert res.success, res.error
        assert res.params["count"] >= 10 and "0xF200" in res.params["median_interval_ms"]
        assert res.request_pdu == "2A0300" and res.response_pdu == "6A"


@pytest.mark.asyncio
@pytest.mark.parametrize("override,message", [
    ({"min_count": 500}, "expected at least 500"),
    ({"max_count": 1}, "expected at most 1"),
    ({"interval_ms": 100, "tolerance_pct": 20}, "median interval"),
    ({"payload_length": 2}, "payload 4 byte(s), expected 2"),
    ({"payload_min": 5}, "below payload_min 5"),
    ({"payload_max": -1}, "above payload_max -1"),
])
async def test_step_fails_with_one_wrong_expected_value(override, message):
    """Fail-first: the same step with one value changed must fail, naming it."""
    async with Harness(_model()) as h:
        res = await _run(h, _step(**override))
        assert not res.success and message in res.error, res.error


@pytest.mark.asyncio
async def test_step_interval_needs_two_messages():
    async with Harness(_model()) as h:
        res = await _run(h, _step(rate="slow", window_ms=100, interval_ms=1000))
        assert not res.success and "too few to measure" in res.error


@pytest.mark.asyncio
async def test_step_save_as_feeds_the_assert_step():
    async with Harness(_model()) as h:
        ex = h.executor()
        await h.extended()
        res = await ex._execute_step(_step(window_ms=300, save_as="pos"), 0)
        n = res.params["count"]
        assert len(ex.variables["pos"]) == 4 * n
        ok = await ex._execute_step({"action": "assert", "variable": "pos", "length": 4 * n}, 1)
        bad = await ex._execute_step({"action": "assert", "variable": "pos", "length": 4 * n + 1}, 2)
        assert ok.success and not bad.success


@pytest.mark.asyncio
async def test_step_expect_nrc_and_missing_can_id():
    async with Harness(_model()) as h:
        res = await h.executor()._execute_step(_step(expect_nrc="0x7F"), 0)   # default session
        assert res.success and res.nrc == 0x7F
    async with Harness(_model(), config={}) as h:
        res = await _run(h, _step())
        assert not res.success and "No periodic CAN ID" in res.error
        res = await _run(h, _step(periodic_can_id="0x5E8", window_ms=100))
        assert res.success


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def _errors(step):
    return validate_job_schema("j", {"steps": [{"action": "read_periodic", **step}]})


def test_schema_accepts_a_full_step():
    assert _errors(dict(rate="medium", dids=["0xF200", 1], window_ms=500, periodic_can_id="0x5E8",
                        save_as="v", min_count=3, max_count=8, interval_ms=100, tolerance_pct=20,
                        payload_length=4, payload_min=-1, payload_max=1, payload_signed=True)) == []


@pytest.mark.parametrize("step,fragment", [
    ({"dids": [0]}, "'rate'"),
    ({"rate": "turbo", "dids": [0]}, "'rate'"),
    ({"rate": "fast"}, "'dids'"),
    ({"rate": "fast", "dids": []}, "'dids'"),
    ({"rate": "fast", "dids": ["0xA000"]}, "not a periodic DID"),
    ({"rate": "fast", "dids": [0], "window_ms": 0}, "'window_ms'"),
    ({"rate": "fast", "dids": [0], "min_count": -1}, "'min_count'"),
    ({"rate": "fast", "dids": [0], "tolerance_pct": 10}, "needs 'interval_ms'"),
    ({"rate": "fast", "dids": [0], "periodic_can_id": "zz"}, "'periodic_can_id'"),
    ({"rate": "fast", "dids": [0], "min_cnt": 3}, "unknown key 'min_cnt'"),
])
def test_schema_rejects(step, fragment):
    assert any(fragment in e for e in _errors(step)), _errors(step)


def test_action_is_in_the_key_table():
    assert "read_periodic" in ACTION_STEP_KEYS
