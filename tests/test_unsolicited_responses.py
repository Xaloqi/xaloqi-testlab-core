# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
tests/test_unsolicited_responses.py — a PDU on rx_id is the answer to the
request in flight only when its SID (and sub-function, where the request has
one) matches. Anything else is kept in an unsolicited queue and read with
``UdsTester.wait_unsolicited()`` (TestLab#175).
"""
import asyncio
from typing import Sequence

import pytest

from xaloqi.tester import UdsTester, NrcError
from xaloqi.tester import TimeoutError as UdsTimeoutError
from xaloqi.tester.transport.virtual import VirtualBus
from xaloqi.tester._isotp import IsoTpEngine

_engine = IsoTpEngine()


async def _send(ecu_bus: VirtualBus, pdu: bytes) -> None:
    frames = _engine.encode(pdu)
    await ecu_bus.send(0x7E8, frames[0])
    if len(frames) > 1:
        await ecu_bus.recv(timeout=0.5)  # tester's Flow Control
        for cf in frames[1:]:
            await ecu_bus.send(0x7E8, cf)


async def _next_request(ecu_bus: VirtualBus) -> bytes:
    while True:
        res = await ecu_bus.recv(timeout=2.0)
        assert res is not None, "no request from the tester"
        _, frame = res
        return bytes(frame[1:1 + (frame[0] & 0x0F)])


class Rig:
    def __init__(self, name: str, **kw) -> None:
        self.tester_bus, self.ecu_bus = VirtualBus.pair(name)
        kw.setdefault("keepalive", False)
        kw.setdefault("timeout", 0.15)
        self.tester = UdsTester(self.tester_bus, rx_id=0x7E8, tx_id=0x7DF, **kw)

    async def __aenter__(self) -> "Rig":
        await self.tester.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.tester.__aexit__(*exc)


@pytest.mark.asyncio
async def test_late_response_is_not_the_answer_to_the_next_request():
    async with Rig("uns_late") as rig:
        # Request 1 gets no answer in time.
        with pytest.raises(UdsTimeoutError):
            await rig.tester.raw_request(bytes([0x22, 0xF1, 0x90]), timeout=0.05)
        await _next_request(rig.ecu_bus)
        # Its answer arrives late, then request 2 is answered properly.
        await _send(rig.ecu_bus, bytes([0x62, 0xF1, 0x90, 0xAA]))

        async def ecu():
            req = await _next_request(rig.ecu_bus)
            assert req == bytes([0x10, 0x03])
            await asyncio.sleep(0.02)
            await _send(rig.ecu_bus, bytes([0x50, 0x03, 0x00, 0x32, 0x01, 0xF4]))

        task = asyncio.create_task(ecu())
        resp = await rig.tester.raw_request(bytes([0x10, 0x03]))
        await task
        assert resp[:2] == bytes([0x50, 0x03])
        # The late answer is kept, not dropped.
        assert await rig.tester.wait_unsolicited(0.05) == bytes([0x62, 0xF1, 0x90, 0xAA])


@pytest.mark.asyncio
async def test_stray_positive_response_with_another_sid_is_queued():
    async with Rig("uns_stray") as rig:
        async def ecu():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x71, 0x01, 0xFF, 0x00]))   # not for 22
            await asyncio.sleep(0.01)
            await _send(rig.ecu_bus, bytes([0x62, 0xF1, 0x90, 0x11]))

        task = asyncio.create_task(ecu())
        resp = await rig.tester.raw_request(bytes([0x22, 0xF1, 0x90]))
        await task
        assert resp == bytes([0x62, 0xF1, 0x90, 0x11])
        assert await rig.tester.wait_unsolicited(0.05) == bytes([0x71, 0x01, 0xFF, 0x00])


@pytest.mark.asyncio
async def test_stray_negative_response_for_another_sid_is_queued():
    async with Rig("uns_stray_nrc") as rig:
        async def ecu():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x7F, 0x31, 0x22]))         # NRC for 31
            await asyncio.sleep(0.01)
            await _send(rig.ecu_bus, bytes([0x62, 0xF1, 0x90, 0x11]))

        task = asyncio.create_task(ecu())
        resp = await rig.tester.raw_request(bytes([0x22, 0xF1, 0x90]))   # no NrcError
        await task
        assert resp == bytes([0x62, 0xF1, 0x90, 0x11])
        assert await rig.tester.wait_unsolicited(0.05) == bytes([0x7F, 0x31, 0x22])


@pytest.mark.asyncio
async def test_matching_negative_response_still_raises():
    async with Rig("uns_nrc") as rig:
        async def ecu():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x7F, 0x22, 0x31]))

        task = asyncio.create_task(ecu())
        with pytest.raises(NrcError) as ei:
            await rig.tester.raw_request(bytes([0x22, 0xF1, 0x90]))
        await task
        assert ei.value.nrc == 0x31
        with pytest.raises(UdsTimeoutError):
            await rig.tester.wait_unsolicited(0.02)


@pytest.mark.asyncio
async def test_event_59_0e_while_22_f190_is_in_flight():
    """An unsolicited 59 0E arriving mid-request is an event, not the DID answer."""
    async with Rig("uns_event") as rig:
        event = bytes([0x59, 0x0E, 0x00, 0x12, 0x34, 0x56, 0x08])

        async def ecu():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, event)
            await asyncio.sleep(0.01)
            await _send(rig.ecu_bus, bytes([0x62, 0xF1, 0x90, 0x42]))

        task = asyncio.create_task(ecu())
        resp = await rig.tester.raw_request(bytes([0x22, 0xF1, 0x90]))
        await task
        assert resp == bytes([0x62, 0xF1, 0x90, 0x42])
        assert await rig.tester.wait_unsolicited(0.05) == event


@pytest.mark.asyncio
async def test_solicited_19_0e_matches_on_sub_function_unsolicited_does_not():
    async with Rig("uns_subfn") as rig:
        # 19 0E in flight; the answer is 59 0E ...
        async def ecu_ok():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x59, 0x0E, 0xFF, 0x01]))

        task = asyncio.create_task(ecu_ok())
        resp = await rig.tester.raw_request(bytes([0x19, 0x0E]))
        await task
        assert resp == bytes([0x59, 0x0E, 0xFF, 0x01])
        with pytest.raises(UdsTimeoutError):
            await rig.tester.wait_unsolicited(0.02)

        # ... but with 19 02 in flight, a 59 0E is not (same SID, other sub-function).
        async def ecu_event():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x59, 0x0E, 0x00, 0x01]))
            await asyncio.sleep(0.01)
            await _send(rig.ecu_bus, bytes([0x59, 0x02, 0xFF]))

        task = asyncio.create_task(ecu_event())
        resp = await rig.tester.raw_request(bytes([0x19, 0x02, 0xFF]))
        await task
        assert resp == bytes([0x59, 0x02, 0xFF])
        assert await rig.tester.wait_unsolicited(0.05) == bytes([0x59, 0x0E, 0x00, 0x01])


@pytest.mark.asyncio
async def test_suppress_bit_is_masked_in_the_sub_function_match():
    async with Rig("uns_suppress") as rig:
        async def ecu():
            await _next_request(rig.ecu_bus)
            await _send(rig.ecu_bus, bytes([0x7E, 0x00]))

        task = asyncio.create_task(ecu())
        assert await rig.tester.raw_request(bytes([0x3E, 0x80])) == bytes([0x7E, 0x00])
        await task


@pytest.mark.asyncio
async def test_wait_unsolicited_reads_the_bus_when_no_request_is_in_flight():
    async with Rig("uns_idle") as rig:
        await _send(rig.ecu_bus, bytes([0x59, 0x0E, 0x00, 0x01]))
        assert await rig.tester.wait_unsolicited(0.2) == bytes([0x59, 0x0E, 0x00, 0x01])
        with pytest.raises(UdsTimeoutError):
            await rig.tester.wait_unsolicited(0.02)
