# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""The simulator's answers, byte for byte, against the real EDS stack.

test_sim_request_shape.py compares the class of an answer (positive / NRC).
This compares the bytes, where the class says too little: the 0x19 record
layouts, the SecurityAccess attempt counter (0x35, 0x36, then 0x37), the 0x34
maxNumberOfBlockLength, a routine answer without a status byte, the stack's own
DIDs (F186, FF00), 0x2A / 0x2F from the model's periodic and IO-controlled DIDs.

fixtures/stack_byte_probes.json holds the compiled stack's exact answer for
each probe (its class where the answer carries a fresh seed):
- "probes": EDS basic_ecu, replayed with the model of its config;
- "model": EDS robot_joint_controller_ecu (periodic, IO-controlled DIDs, DTC
  records), replayed with the model from its YAML and from the
  eds_description.json codegen writes for it.

Where the simulator deliberately differs, the probe is in _KNOWN with the
decision; a listed probe must still differ (strict).

Origin: TestLab#95, #102.
"""
import json
from pathlib import Path

import pytest

from xaloqi import sim
from xaloqi.tester._security import derive_key

_FIX = Path(__file__).parent / "fixtures"
_DOC = json.loads((_FIX / "stack_byte_probes.json").read_text())
_BASIC = sim.EcuModel.from_config(_FIX / "basic_ecu_diagnostics_config.yaml")
_ROBOT_YAML = sim.EcuModel.from_config(_FIX / "robot_joint_controller_ecu_diagnostics_config.yaml")
_ROBOT_DESC = sim.EcuModel.from_description(_FIX / "robot_joint_controller_ecu.eds_description.json")

# The description lists DTCs by code; the stack reports them in config order.
_DESC_ORDER = "eds_description.json lists DTCs by code, the stack in config order; decided: keep"
# A stub DID's value is zeros on the stack unless default_value says otherwise;
# on an ECU the application owns it. The model keeps the built-in VIN.
_VALUE = "DID values are the application's; the model keeps the built-in value (#95)"
_KNOWN = {
    "basic": {"10 03 | 22 F190 F186": _VALUE},
    "robot": {},
}
_KNOWN["description"] = {"19 0A": _DESC_ORDER, "19 08 FF FF": _DESC_ORDER}


def _answer(model, probe) -> str:
    state = sim.EcuState(model)
    for step in probe["steps"]:
        if step.startswith("UNLOCK"):
            level = int(step[6:] or 1)
            seed = sim.handle_request(bytes([0x27, 2 * level - 1]), state, False)
            key = derive_key(bytes(seed[2:]), level, quiet=True)
            assert sim.handle_request(bytes([0x27, 2 * level]) + key, state, False)[0] == 0x67
        else:
            sim.handle_request(bytes.fromhex(step.replace(" ", "")), state, False)
    rsp = sim.handle_request(bytes.fromhex(probe["request"]), state, False)
    if probe["stack"] in ("pos", "none") or probe["stack"].startswith("NRC:"):
        if rsp is None:
            return "none"
        return f"NRC:{rsp[2]:02X}" if rsp[0] == 0x7F else "pos"
    return rsp.hex().upper() if rsp is not None else "none"


def _check(model, probe, known):
    got = _answer(model, probe)
    reason = known.get(probe["name"])
    if reason is not None:
        assert got != probe["stack"], f"{probe['name']!r} now matches the stack; remove it ({reason})"
        pytest.xfail(reason)
    assert got == probe["stack"], f"stack answers {probe['stack']}, simulator {got}"


@pytest.mark.parametrize("probe", _DOC["probes"], ids=lambda p: p["name"])
def test_basic_ecu_bytes_match_stack(probe):
    _check(_BASIC, probe, _KNOWN["basic"])


@pytest.mark.parametrize("source,model", [("robot", _ROBOT_YAML), ("description", _ROBOT_DESC)],
                         ids=["yaml", "description"])
@pytest.mark.parametrize("probe", _DOC["model"]["probes"], ids=lambda p: p["name"])
def test_model_ecu_bytes_match_stack(probe, source, model):
    _check(model, probe, _KNOWN[source])
