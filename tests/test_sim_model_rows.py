# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Simulator rows the stack fixtures cannot show, checked against the stack's source.

The Professional harness registers no WWH-OBD group, and
a probe cannot wait out the 10 s SecurityAccess delay, so these rows are unit
tests written from the EDS v1.35.0 source (core/uds_services/service_0x19.c,
service_0x2E.c, core/uds_security.c) instead of fixture probes.

Origin: TestLab#95, #102.
"""
from pathlib import Path

from xaloqi import sim
from xaloqi.tester._security import derive_key

_FIX = Path(__file__).parent / "fixtures"
_ROBOT = _FIX / "robot_joint_controller_ecu_diagnostics_config.yaml"
_ROBOT_DESC = _FIX / "robot_joint_controller_ecu.eds_description.json"


def _send(state, hexstr):
    return sim.handle_request(bytes.fromhex(hexstr.replace(" ", "")), state, False)


def _unlock(state, level=1):
    seed = _send(state, f"27 {2 * level - 1:02X}")
    key = derive_key(bytes(seed[2:]), level, quiet=True)
    assert sim.handle_request(bytes([0x27, 2 * level]) + key, state, False)[0] == 0x67


# ── 0x19 with DTC records (service_0x19.c: 0x04, 0x06, 0x16, 0x1A) ──────────

def test_records_the_model_declares_are_served_without_data():
    state = sim.EcuState(sim.EcuModel.from_config(_ROBOT))
    # A00101 has snapshot 0x01, extended-data 0x01 (occurrence counter, nothing
    # stored) and 0x02 (aging counter: always stored, 0; EDS#827)
    assert _send(state, "19 04 A0 01 01 01").hex() == "5904a0010150"
    assert _send(state, "19 06 A0 01 01 01").hex() == "5906a0010150"
    assert _send(state, "19 06 A0 01 01 02").hex() == "5906a00101500200"
    assert _send(state, "19 06 A0 01 01 FF").hex() == "5906a00101500200"
    assert _send(state, "19 04 A0 01 01 02") == bytes.fromhex("7F1931")      # not its record
    assert _send(state, "19 16 01").hex() == "591601"                          # supported, none stored
    assert _send(state, "19 16 02").hex() == "591602a001015000d001005000"     # aging counter 0; D00100: EDS#870
    assert _send(state, "19 16 03") == bytes.fromhex("7F1931")                # no DTC has it
    assert _send(state, "19 16 F0") == bytes.fromhex("7F1931")                # above 0xEF
    assert _send(state, "19 1A 01").hex() == "591aff01a0010150d0010050"       # record + DTC + status
    assert _send(state, "19 1A 02").hex() == "591aff02a0010150d0010050"       # record + DTC + status
    assert _send(state, "19 1A 03").hex() == "591aff"                         # mask only
    assert _send(state, "19 1A 00") == bytes.fromhex("7F1931")                # 0x01..0xFD only
    assert _send(state, "19 16") == bytes.fromhex("7F1913")


def test_without_extended_data_0x16_and_0x1A_are_not_supported():
    state = sim.EcuState(sim.EcuModel.from_config(_FIX / "basic_ecu_diagnostics_config.yaml"))
    assert _send(state, "19 16 01") == bytes.fromhex("7F1912")
    assert _send(state, "19 1A 01") == bytes.fromhex("7F1912")
    assert _send(state, "19 16") == bytes.fromhex("7F1912")   # 0x12 before the length check


def test_description_brings_the_same_records():
    state = sim.EcuState(sim.EcuModel.from_description(_ROBOT_DESC))
    assert _send(state, "19 1A 01").hex() == "591aff01a0010150d0010050"
    assert _send(state, "19 04 A0 01 01 01").hex() == "5904a0010150"


def test_0x55_needs_a_functional_group():
    cfg = {"dids": [{"id": "0xF190", "data_length": 17}],
           "dtcs": [{"code": "0xC00100", "description": "x"}], "wwh_obd": {"functional_group": "0x33"}}
    state = sim.EcuState(sim.EcuModel.from_config(cfg))
    state.permanent_dtcs.add(0xC00100)
    assert _send(state, "19 55 33").hex() == "5955" + "33ff04" + "c0010050"
    assert _send(state, "19 55 34") == bytes.fromhex("7F1931")
    # the ECU's one DTCFormatIdentifier becomes J2012-DA format 04 (EDS#602)
    assert _send(state, "19 01 FF").hex() == "5901ff040001"
    del cfg["wwh_obd"]
    assert _send(sim.EcuState(sim.EcuModel.from_config(cfg)), "19 55 33") == bytes.fromhex("7F1912")


def test_fault_detection_counter_reports_1_to_126_only():
    state = sim.EcuState(sim.EcuModel.from_config(_ROBOT))
    state.fault_counters.update({0xA00101: 0x05, 0xA00201: 0x7F, 0xA00103: 0x00, 0xA00301: 0xF0})
    assert _send(state, "19 14").hex() == "5914a0010105"


def test_clear_keeps_configured_dtcs_untested_since_clear():
    state = sim.EcuState(sim.EcuModel.from_config(_ROBOT))
    state.dtcs = [(c, 0x09) for c, _ in state.dtcs]
    state.fault_counters[0xA00101] = 5
    assert _send(state, "14 A0 01 01") == bytes([0x54])
    assert dict(state.dtcs)[0xA00101] == 0x50 and dict(state.dtcs)[0xA00201] == 0x09
    assert 0xA00101 not in state.fault_counters
    assert _send(state, "14 FF FF FF") == bytes([0x54])
    assert {st for _, st in state.dtcs} == {0x50}


# ── 0x27 delay (core/uds_security.c: 3 attempts, 10000 ms) ──────────────────

def test_security_delay_ends_after_ten_seconds():
    now = [100.0]
    state = sim.EcuState(clock=lambda: now[0])
    _send(state, "10 03")
    for nrc in ("35", "35", "36"):
        _send(state, "27 01")
        assert _send(state, "27 02 00000000").hex() == f"7f27{nrc}"
    assert _send(state, "27 01").hex() == "7f2737"
    now[0] += 9.9
    assert _send(state, "27 01").hex() == "7f2737"
    now[0] += 0.2
    assert _send(state, "27 01")[0] == 0x67        # delay over, three tries again
    _unlock_key = derive_key(sim._SEED, 1, quiet=True)
    assert sim.handle_request(bytes([0x27, 0x02]) + _unlock_key, state, False)[0] == 0x67


def test_the_built_in_set_has_the_attempt_counter_too():
    state = sim.EcuState()
    _send(state, "10 03")
    answers = []
    for _ in range(3):
        _send(state, "27 01")
        answers.append(_send(state, "27 02 00000000")[2])
    assert answers == [0x35, 0x35, 0x36]


# ── 0x2E order and write_range (service_0x2E.c, EDS#449, toolchain#257) ─────

def test_write_checks_length_before_security_then_range():
    cfg = {"dids": [{"id": "0xD910", "data_length": 2, "access": ["read", "write"],
                     "min_session": "extended", "write_security_level": 2,
                     "write_range": {"min": 3800, "max": 4350}}]}
    state = sim.EcuState(sim.EcuModel.from_config(cfg))
    _send(state, "10 03")
    _unlock(state, 1)                                   # level 1 is not the DID's level 2
    assert _send(state, "2E D910 01") == bytes.fromhex("7F2E13")       # length first
    assert _send(state, "2E D910 0FA0") == bytes.fromhex("7F2E33")     # then security
    _unlock(state, 2)
    assert _send(state, "2E D910 0FA0") == bytes.fromhex("6ED910")     # 4000: inside
    assert _send(state, "2E D910 0ED7") == bytes.fromhex("7F2E31")     # 3799: below min
    assert _send(state, "2E D910 10FF") == bytes.fromhex("7F2E31")     # 4351: above max


# ── description: the ECU's own service table ────────────────────────────────

def test_description_service_table_gates_and_refuses_unlisted_services():
    model = sim.EcuModel.from_description(_ROBOT_DESC)
    assert 0x29 not in model.services
    state = sim.EcuState(model)
    assert _send(state, "29 00") == bytes.fromhex("7F2911")          # not in this ECU's table
    assert _send(state, "14 FF FF FF") == bytes([0x54])                # default session, as listed
    assert _send(state, "2E A010 00000001") == bytes.fromhex("7F2E7F")
    del model.services[0x14]
    assert _send(state, "14 FF FF FF") == bytes.fromhex("7F1411")


def test_description_version_must_be_1():
    import pytest
    with pytest.raises(ValueError, match="version 2.0.0"):
        sim.EcuModel.from_description({"description_version": "2.0.0"})


def test_f186_follows_the_session():
    state = sim.EcuState(sim.EcuModel.from_config(_ROBOT))
    assert _send(state, "22 F186").hex() == "62f18601"
    _send(state, "10 02")
    assert _send(state, "22 F186").hex() == "62f18602"
    _send(state, "10 01")
    _send(state, "10 03")
    _unlock(state)
    assert _send(state, "22 F186").hex() == "62f18603"
    assert _send(state, "2E F186 03") == bytes.fromhex("7F2E31")       # read-only
