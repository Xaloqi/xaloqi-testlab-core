# SPDX-License-Identifier: Apache-2.0
"""T1 (Xaloqi/EDS#388, #145, #654): DTC record actions and io_control.

read_dtc_snapshot   0x19 0x03 (no dtc) / 0x04 (dtc, record)
read_dtc_extdata    0x19 0x06 (dtc, record) / 0x16 (record) / 0x1A (record, supported)
io_control          0x2F (did, param, data)

0x05 is not an action: EDS does not serve it (EDS#733 decision, EDS#734).

The stub answers with the bytes EDS's bms_ecu example sent on native_sim
(scripts/e2e_dtc_records.py, 2026-12-11) after routine 0xBBF0 set DTC
0xD10100: snapshot 0x01 "pack" (DB00 DB01 DD00 DE00) and 0x02 "cells"
(DC01-DC04), extended data 0x01 (occurrence counter) and 0x10 (group).
Record and DID lengths are not on the wire; the runner takes them from the
merged diagnostics_config (dids[].data_length, dtc_extended_data).
"""

from __future__ import annotations

import asyncio

import pytest

from xaloqi.runner import CampaignExecutor, validate_job_schema
from xaloqi.tester import NrcError, UdsTester, VirtualBus

DTC = bytes.fromhex("D10100")
PACK = bytes.fromhex("01 04 DB00 00057300 DB01 0000 DD00 41 DE00 7D")
CELLS = bytes.fromhex("02 04 DC01 C990 DC02 AE60 DC03 AE60 DC04 AE60")
EXT = bytes.fromhex("01 01 10 01")

RESPONSES = {
    bytes.fromhex("19 03"): bytes.fromhex("59 03 D10100 01 D10100 02"),
    bytes.fromhex("19 04 D10100 FF"): b"\x59\x04" + DTC + b"\x7F" + PACK + CELLS,
    bytes.fromhex("19 04 D10100 02"): b"\x59\x04" + DTC + b"\x7F" + CELLS,
    bytes.fromhex("19 04 D10200 FF"): b"\x59\x04" + bytes.fromhex("D10200") + b"\x50",
    bytes.fromhex("19 06 D10100 FF"): b"\x59\x06" + DTC + b"\x7F" + EXT,
    bytes.fromhex("19 06 D10100 10"): b"\x59\x06" + DTC + b"\x7F" + bytes.fromhex("10 01"),
    bytes.fromhex("19 16 01"): bytes.fromhex("59 16 01 D10100 7F 02 D10300 2F 01"),
    bytes.fromhex("19 1A 10"): bytes.fromhex("59 1A FF 10 D10100 7F D10200 50"),
    bytes.fromhex("19 1A 20"): bytes.fromhex("59 1A FF"),
    bytes.fromhex("2F A0 20 03 01"): bytes.fromhex("6F A0 20 03 01"),
    bytes.fromhex("2F A0 20 00"): bytes.fromhex("6F A0 20 00 00"),
}

# The parts of bms_ecu's diagnostics_config.yaml the runner merges.
ECU_CONFIG = {
    "dids": [{"id": f"0x{d:04X}", "data_length": n} for d, n in (
        (0xDB00, 4), (0xDB01, 2), (0xDD00, 1), (0xDE00, 1),
        (0xDC01, 2), (0xDC02, 2), (0xDC03, 2), (0xDC04, 2))],
    "dtc_extended_data": [
        {"record_number": "0x01", "content": "occurrence_counter"},
        {"record_number": "0x10", "content": "app", "length": 1},
    ],
}


class StubEcu:
    def __init__(self):
        self.requests = []

    async def handle(self, pdu: bytes, timeout=None) -> bytes:
        self.requests.append(bytes(pdu))
        if bytes(pdu) in RESPONSES:
            return RESPONSES[bytes(pdu)]
        nrc = 0x31 if pdu[0] in (0x19, 0x2F) else 0x11
        raise NrcError(pdu[0], nrc, "requestOutOfRange" if nrc == 0x31 else "serviceNotSupported")


def _tester(stub: StubEcu) -> UdsTester:
    t, _ = VirtualBus.pair(f"t1{id(stub)}")
    tester = UdsTester(t, rx_id=0x7E8, tx_id=0x7DF, keepalive=False)
    tester._request = stub.handle
    tester._last_latency_ms = 0.0
    return tester


def _run(steps, config=None):
    stub = StubEcu()
    cfg = {**(config if config is not None else ECU_CONFIG),
           "jobs": {"j": {"on_failure": "continue", "steps": steps}}}
    ex = CampaignExecutor(cfg, "cfg.yaml", _tester(stub))
    res = asyncio.run(ex.execute_job("j"))
    return res, ex, stub


# ── tester API ────────────────────────────────────────────────────────────────

def test_snapshot_identification_lists_dtc_record_pairs():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_snapshot_ids())
    assert [(x.code, x.record_number) for x in r.records] == [(0xD10100, 1), (0xD10100, 2)]


def test_snapshot_records_are_split_with_did_lengths():
    t = _tester(StubEcu())
    lengths = {d["id"]: d["data_length"] for d in ECU_CONFIG["dids"]}
    lengths = {int(k, 16): v for k, v in lengths.items()}
    r = asyncio.run(t.read_dtc_snapshot(0xD10100, 0xFF, lengths))
    assert (r.code, r.status_mask, r.complete) == (0xD10100, 0x7F, True)
    assert [x.record_number for x in r.records] == [1, 2]
    assert r.records[0].dids == {0xDB00: bytes.fromhex("00057300"), 0xDB01: b"\x00\x00",
                                 0xDD00: b"\x41", 0xDE00: b"\x7D"}
    assert r.records[1].dids[0xDC01] == bytes.fromhex("C990")
    assert r.payload == PACK + CELLS


def test_snapshot_without_lengths_is_not_split_but_kept():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_snapshot(0xD10100))
    assert r.complete is False and r.records == [] and r.payload == PACK + CELLS
    one = asyncio.run(t.read_dtc_snapshot(0xD10100, 0x02))      # one record asked
    assert one.complete and [x.record_number for x in one.records] == [2]
    assert one.records[0].dids is None and one.records[0].data == CELLS[1:]


def test_nothing_stored_is_an_empty_payload():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_snapshot(0xD10200))
    assert (r.status_mask, r.payload, r.records, r.complete) == (0x50, b"", [], True)


def test_extdata_by_dtc_with_and_without_lengths():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_extdata(0xD10100, 0xFF, {0x01: 1, 0x10: 1}))
    assert [(x.record_number, x.data) for x in r.records] == [(1, b"\x01"), (0x10, b"\x01")]
    assert asyncio.run(t.read_dtc_extdata(0xD10100)).complete is False
    one = asyncio.run(t.read_dtc_extdata(0xD10100, 0x10))
    assert [(x.record_number, x.data) for x in one.records] == [(0x10, b"\x01")]


def test_extdata_by_record_number_0x16():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_extdata_by_record(0x01, length=1))
    assert [(e.code, e.status_mask, e.data) for e in r.entries] == \
        [(0xD10100, 0x7F, b"\x02"), (0xD10300, 0x2F, b"\x01")]
    unknown = asyncio.run(t.read_dtc_extdata_by_record(0x01))
    assert unknown.complete is False and unknown.entries == []


def test_supported_extdata_record_0x1a():
    t = _tester(StubEcu())
    r = asyncio.run(t.read_dtc_extdata_supported(0x10))
    assert [(d.code, d.status_mask) for d in r.dtcs] == [(0xD10100, 0x7F), (0xD10200, 0x50)]
    assert asyncio.run(t.read_dtc_extdata_supported(0x20)).dtcs == []


def test_io_control_request_and_echo():
    stub = StubEcu()
    t = _tester(stub)
    r = asyncio.run(t.io_control(0xA020, 0x03, b"\x01"))
    assert stub.requests[-1] == bytes.fromhex("2F A0 20 03 01")
    assert (r.did, r.param, r.control_state) == (0xA020, 0x03, b"\x01")
    with pytest.raises(NrcError) as e:
        asyncio.run(t.io_control(0xA021, 0x03, b"\x01"))
    assert e.value.nrc == 0x31


# ── runner actions ───────────────────────────────────────────────────────────

def test_read_dtc_snapshot_steps():
    res, ex, stub = _run([
        {"action": "read_dtc_snapshot", "record_count": 2, "save_as": "ids"},
        {"action": "read_dtc_snapshot", "dtc": "0xD10100", "record_count": 2, "save_as": "snap"},
        {"action": "assert", "variable": "snap", "contains": "DC01C990"},
        {"action": "read_dtc_snapshot", "dtc": "0xD10200", "record_count": 0, "save_as": "none"},
        {"action": "assert", "variable": "none", "length": 0},
        {"action": "read_dtc_snapshot", "dtc": "0xD10100", "record_count": 1},   # wrong count
    ])
    ok = [s.success for s in res.steps]
    assert ok == [True, True, True, True, True, False], [s.error for s in res.steps]
    assert stub.requests[:2] == [bytes.fromhex("19 03"), bytes.fromhex("19 04 D10100 FF")]
    assert res.steps[1].params["records"]["0x01"]["0xDB00"] == "00057300"
    assert "Expected 1 record(s), ECU reported 2" in res.steps[5].error


def test_read_dtc_snapshot_without_ecu_config_cannot_count():
    res, _, _ = _run([{"action": "read_dtc_snapshot", "dtc": "0xD10100", "record_count": 2}],
                     config={})
    assert not res.steps[0].success
    assert "lengths are unknown" in res.steps[0].error


def test_read_dtc_extdata_steps():
    res, _, stub = _run([
        {"action": "read_dtc_extdata", "dtc": "0xD10100", "record_count": 2, "save_as": "ext"},
        {"action": "assert", "variable": "ext", "contains": "0101"},
        {"action": "read_dtc_extdata", "record": "0x01", "record_count": 2},
        {"action": "read_dtc_extdata", "record": "0x10", "supported": True, "record_count": 2},
        {"action": "read_dtc_extdata", "dtc": "0xD10100", "record": "0x99"},   # NRC 0x31
    ])
    assert [s.success for s in res.steps] == [True, True, True, True, False], \
        [s.error for s in res.steps]
    assert stub.requests == [bytes.fromhex(h) for h in
                             ("19 06 D10100 FF", "19 16 01", "19 1A 10", "19 06 D10100 99")]
    assert res.steps[2].params["entries"] == {"0xD10100": "02", "0xD10300": "01"}
    assert res.steps[4].nrc == 0x31


def test_io_control_steps():
    res, ex, stub = _run([
        {"action": "io_control", "did": "0xA020", "param": "short_term_adjustment",
         "data": "01", "save_as": "state"},
        {"action": "assert", "variable": "state", "contains": "01"},
        {"action": "io_control", "did": "0xA020", "param": "return_control_to_ecu"},
        {"action": "io_control", "did": "0xA020", "param": "0x03", "data": "01"},
    ])
    assert [s.success for s in res.steps] == [True, True, True, True]
    assert stub.requests == [bytes.fromhex(h) for h in
                             ("2F A0 20 03 01", "2F A0 20 00", "2F A0 20 03 01")]


def test_schema_validation_of_the_new_actions():
    def errs(step):
        return validate_job_schema("j", {"steps": [step]})
    assert errs({"action": "read_dtc_snapshot", "dtc": "0xD10100", "record": "0x01"}) == []
    assert errs({"action": "read_dtc_extdata", "record": "0x01"}) == []
    assert errs({"action": "io_control", "did": "0xA020", "param": "freeze_current_state"}) == []
    assert any("'dtc' (0x06) or 'record'" in e for e in errs({"action": "read_dtc_extdata"}))
    assert any("supported" in e for e in
               errs({"action": "read_dtc_extdata", "dtc": "0xD10100", "supported": True}))
    assert any("'param' must be one of" in e for e in
               errs({"action": "io_control", "did": "0xA020", "param": "freeze"}))
    assert any("'did' is required" in e for e in errs({"action": "io_control"}))
    assert any("unknown key" in e for e in
               errs({"action": "read_dtc_snapshot", "dtc": "0xD10100", "records": 2}))
    # 0x05 (stored data) is not an action: EDS does not serve it (EDS#734).
    assert any("unknown action" in e for e in errs({"action": "read_dtc_stored_data"}))
