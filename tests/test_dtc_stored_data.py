# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
tests/test_dtc_stored_data.py — SID 0x19 0x05 reportDTCStoredDataByRecordNumber
and the `read_dtc_stored_data` action (TestLab#174, Xaloqi/EDS#734).

Wire format (ISO 14229-1:2026 §11.3.1.5-7, as EDS serves it):
    request   19 05 <recNo>
    response  59 05 {recNo DTC(3) status nIds {DID(2) data}*}*
    nothing stored for a supported number: 59 05 <recNo> (no DTC)
    unknown number (0x00 included) 0x31; no stored-data layout 0x12; length 0x13.

The bytes are what EDS's robot_joint_controller_ecu sends (record 0x01 of DTC
0xA00101, "first", DIDs 0xA003 motor temperature 1 byte, 0xA000 position 4
bytes), as scripts/e2e_dtc_stored_data.py expects them: 59 05 01 A00101
<status> 02 A003 8C A000 <pos>.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from xaloqi import sim
from xaloqi.runner import CampaignExecutor, validate_job_schema
from xaloqi.tester import NrcError, TransportError, UdsTester, VirtualBus

_CORE = Path(__file__).resolve().parent.parent
_ROBOT = _CORE / "examples" / "periodic" / "robot_joint_controller_ecu_diagnostics_config.yaml"

DTC = bytes.fromhex("A00101")
ENTRY = bytes.fromhex("01 A00101 2F 02 A003 8C A000 00001A2B")

RESPONSES = {
    bytes.fromhex("19 05 01"): b"\x59\x05" + ENTRY,
    bytes.fromhex("19 05 FF"): b"\x59\x05" + ENTRY + bytes.fromhex("02 A00101 2F 01 A003 8C"),
    bytes.fromhex("19 05 03"): bytes.fromhex("59 05 03"),            # supported, nothing stored
    bytes.fromhex("19 05 07"): bytes.fromhex("59 05 08"),            # echoes another number
}
CONFIG = {
    "dids": [{"id": "0xA003", "data_length": 1}, {"id": "0xA000", "data_length": 4}],
    "dtc_stored_data": [{"record_number": "0x01", "update": "first", "dids": ["0xA003", "0xA000"]}],
}
LENGTHS = {0xA003: 1, 0xA000: 4}


class StubEcu:
    def __init__(self):
        self.requests = []

    async def handle(self, pdu: bytes, timeout=None) -> bytes:
        self.requests.append(bytes(pdu))
        if bytes(pdu) in RESPONSES:
            return RESPONSES[bytes(pdu)]
        if pdu[:2] == b"\x19\x05" and len(pdu) != 3:
            raise NrcError(0x19, 0x13, "incorrectMessageLengthOrInvalidFormat")
        raise NrcError(pdu[0], 0x31, "requestOutOfRange")


def _tester(stub: StubEcu) -> UdsTester:
    t, _ = VirtualBus.pair(f"sd{id(stub)}")
    tester = UdsTester(t, rx_id=0x7E8, tx_id=0x7DF, keepalive=False)
    tester._request = stub.handle
    tester._last_latency_ms = 0.0
    return tester


def _run(steps, config=None):
    stub = StubEcu()
    cfg = {**(config if config is not None else CONFIG),
           "jobs": {"j": {"on_failure": "continue", "steps": steps}}}
    ex = CampaignExecutor(cfg, "cfg.yaml", _tester(stub))
    return asyncio.run(ex.execute_job("j")), ex, stub


# ── tester API ───────────────────────────────────────────────────────────────

def test_request_bytes_and_one_record_split_with_did_lengths():
    stub = StubEcu()
    r = asyncio.run(_tester(stub).read_dtc_stored_data(0x01, LENGTHS))
    assert stub.requests == [bytes.fromhex("19 05 01")]
    assert r.complete and len(r.entries) == 1
    e = r.entries[0]
    assert (e.record_number, e.code, e.status_mask) == (1, 0xA00101, 0x2F)
    assert e.dids == {0xA003: b"\x8C", 0xA000: bytes.fromhex("00001A2B")}
    assert r.payload == ENTRY


def test_all_records_0xff_gives_every_entry():
    r = asyncio.run(_tester(StubEcu()).read_dtc_stored_data(0xFF, LENGTHS))
    assert r.complete and [(e.record_number, list(e.dids)) for e in r.entries] == \
        [(1, [0xA003, 0xA000]), (2, [0xA003])]


def test_empty_record_is_a_result_not_an_error():
    r = asyncio.run(_tester(StubEcu()).read_dtc_stored_data(0x03, LENGTHS))
    assert (r.entries, r.payload, r.complete, r.record_number) == ([], b"", True, 3)


def test_without_did_lengths_the_payload_is_kept_but_not_split():
    r = asyncio.run(_tester(StubEcu()).read_dtc_stored_data(0x01))
    assert r.complete is False and r.entries == [] and r.payload == ENTRY


def test_nrc_0x31_reaches_the_caller():
    with pytest.raises(NrcError) as e:
        asyncio.run(_tester(StubEcu()).read_dtc_stored_data(0x02, LENGTHS))
    assert e.value.nrc == 0x31


def test_an_empty_answer_echoing_another_number_is_a_transport_error():
    with pytest.raises(TransportError):
        asyncio.run(_tester(StubEcu()).read_dtc_stored_data(0x07, LENGTHS))


# ── runner action ────────────────────────────────────────────────────────────

def test_step_reads_a_record_and_counts_entries():
    res, ex, stub = _run([
        {"action": "read_dtc_stored_data", "record": "0x01", "record_count": 1, "save_as": "sd"},
        {"action": "assert", "variable": "sd", "contains": "A003" "8C"},
    ])
    assert [s.success for s in res.steps] == [True, True], [s.error for s in res.steps]
    assert stub.requests == [bytes.fromhex("19 05 01")]
    p = res.steps[0].params
    assert p["records"][0]["dtc"] == "0xA00101" and p["records"][0]["dids"] == {
        "0xA003": "8c", "0xA000": "00001a2b"}


def test_step_empty_record_passes_with_count_zero_and_length_zero():
    res, _, _ = _run([
        {"action": "read_dtc_stored_data", "record": 3, "record_count": 0, "save_as": "none"},
        {"action": "assert", "variable": "none", "length": 0},
    ])
    assert [s.success for s in res.steps] == [True, True], [s.error for s in res.steps]


def test_step_record_count_mismatch_fails():
    res, _, _ = _run([{"action": "read_dtc_stored_data", "record": "0xFF", "record_count": 3}])
    assert res.steps[0].success is False and "Expected 3" in res.steps[0].error


def test_step_unknown_record_is_nrc_0x31_and_expect_nrc_passes():
    res, _, _ = _run([{"action": "read_dtc_stored_data", "record": "0x02"}])
    assert res.steps[0].success is False and res.steps[0].nrc == 0x31
    res, _, _ = _run([{"action": "read_dtc_stored_data", "record": "0x02", "expect_nrc": "0x31"},
                      {"action": "read_dtc_stored_data", "record": "0x00", "expect_nrc": 0x31}])
    assert [s.success for s in res.steps] == [True, True]


def test_step_without_lengths_reports_unknown_lengths():
    res, _, _ = _run([{"action": "read_dtc_stored_data", "record": "0x01", "record_count": 1}],
                     config={})
    assert res.steps[0].success is False and "unknown" in res.steps[0].error


def test_schema():
    def errs(step):
        return validate_job_schema("j", {"steps": [step]})
    assert errs({"action": "read_dtc_stored_data", "record": "0x01"}) == []
    assert errs({"action": "read_dtc_stored_data", "record": 0xFF, "record_count": 0,
                 "save_as": "x", "expect_nrc": "0x31"}) == []
    assert errs({"action": "read_dtc_stored_data"}) == []                     # 0xFF
    assert any("unknown key" in e for e in
               errs({"action": "read_dtc_stored_data", "record": 1, "dtc": "0xA00101"}))
    assert any("'record'" in e for e in errs({"action": "read_dtc_stored_data", "record": "0x100"}))


# ── simulator ────────────────────────────────────────────────────────────────

def _send(state, hexstr):
    return sim.handle_request(bytes.fromhex(hexstr.replace(" ", "")), state, False)


def test_sim_answers_from_the_stored_data_layout():
    state = sim.EcuState(sim.EcuModel.from_config(_ROBOT))
    assert _send(state, "19 05 01").hex() == "590501"          # supported, nothing stored
    assert _send(state, "19 05 FF").hex() == "5905ff"          # all, nothing stored
    assert _send(state, "19 05 02") == bytes.fromhex("7F1931")  # not in the layout
    assert _send(state, "19 05 00") == bytes.fromhex("7F1931")  # the legislated record: none
    assert _send(state, "19 05") == bytes.fromhex("7F1913")
    assert _send(state, "19 05 01 00") == bytes.fromhex("7F1913")


def test_sim_without_a_layout_has_no_0x05():
    state = sim.EcuState(sim.EcuModel.from_config(
        _CORE / "tests" / "fixtures" / "basic_ecu_diagnostics_config.yaml"))
    assert _send(state, "19 05 01") == bytes.fromhex("7F1912")
    assert _send(state, "19 05") == bytes.fromhex("7F1912")   # 0x12 before the length check
    assert _send(sim.EcuState(), "19 05 01") == bytes.fromhex("7F1912")


def test_sim_from_a_description_reads_stored_data_per_dtc():
    desc = {"description_version": "1.3.0", "dids": [], "routines": [],
            "dtcs": [{"code": "0xA00101", "severity": "check_at_next_halt",
                      "stored_data": [{"record_number": "0x01", "update": "first",
                                       "dids": ["0xA003"], "data_length": 1}]}]}
    state = sim.EcuState(sim.EcuModel.from_description(desc))
    assert _send(state, "19 05 01").hex() == "590501"
    assert _send(state, "19 05 02") == bytes.fromhex("7F1931")


def test_the_robot_config_is_current():
    cfg = yaml.safe_load(_ROBOT.read_text())
    assert cfg["dtc_stored_data"][0]["record_number"] == "0x01"
