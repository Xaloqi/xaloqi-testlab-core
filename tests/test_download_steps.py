# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Firmware download steps as an EDS ECU takes them.

- transfer_data chunks by the ECU's maxNumberOfBlockLength (TestLab#159): an
  EDS ECU answers 0x34 with 0x0102 and refuses a 0x36 over 256 data bytes
  with 0x13; the simulator now does the same.
- A request_download before transfer_data, or a request_transfer_exit after
  it, is valid YAML that the ECU refuses: the runner warns (TestLab#102).
"""
import asyncio

import pytest

from xaloqi.runner import job_warnings, run_campaign
from xaloqi.tester import _max_block_data_len


@pytest.mark.parametrize("resp,expected", [
    ("74200102", 256), ("74200FFF", 0xFFD), ("7410FF", 0xFD), ("7440000001F4", 498),
    ("7F3422", None), ("7400", None), ("74", None),
])
def test_max_block_data_len(resp, expected):
    assert _max_block_data_len(bytes.fromhex(resp)) == expected


def test_transfer_data_over_256_bytes_passes_on_the_virtual_ecu(tmp_path):
    image = tmp_path / "fw.bin"
    image.write_bytes(bytes(range(256)) * 2 + bytes(88))      # 600 bytes: three blocks
    config = {"jobs": {"dl": {"steps": [
        {"action": "session", "value": "programming"},
        {"action": "security_access", "level": 1},
        {"action": "transfer_data", "file": str(image), "memory_address": "0x08020000"},
    ]}}}
    results = asyncio.run(run_campaign(
        config=config, config_path="x", jobs_to_run=["dl"], interface="virtual",
        rx_id=0x7DF, tx_id=0x7E8, timeout=2.0, verbose=False, virtual=True))
    failed = [(s.action, s.error) for r in results for s in r.steps if not s.success]
    assert not failed, failed


def _job(*actions, **extra):
    steps = []
    for a in actions:
        step = {"action": a}
        if a == "transfer_data":
            step.update(file="fw.bin", memory_address="0x0")
        if a == "request_download":
            step.update(memory_address="0x0", memory_size="0x10")
        steps.append(step)
    for idx, keys in extra.items():
        steps[int(idx[1:])].update(keys)
    return {"steps": steps}


def test_request_download_before_transfer_data_warns():
    w = job_warnings("j", _job("session", "request_download", "transfer_data"))
    assert len(w) == 1 and "steps[1] (request_download) before steps[2] (transfer_data)" in w[0]
    assert "NRC 0x22" in w[0]


def test_request_transfer_exit_after_transfer_data_warns():
    w = job_warnings("j", _job("transfer_data", "request_transfer_exit"))
    assert len(w) == 1 and "steps[1] (request_transfer_exit) after steps[0]" in w[0]
    assert "NRC 0x24" in w[0]


def test_transfer_data_alone_and_a_full_manual_sequence_do_not_warn():
    assert job_warnings("j", _job("session", "transfer_data", "session")) == []
    assert job_warnings("j", _job("request_download", "request_transfer_exit", "transfer_data")) == []


def test_a_step_that_expects_the_refusal_does_not_warn():
    assert job_warnings("j", _job("transfer_data", "request_transfer_exit",
                                  s1={"expect_nrc": "0x24"})) == []


def test_steps_on_another_ecu_do_not_count():
    assert job_warnings("j", _job("request_download", "transfer_data",
                                  s0={"ecu": "bms"}, s1={"ecu": "gw"})) == []


def test_runner_prints_the_warning_and_still_runs(monkeypatch, tmp_path, capsys):
    from xaloqi import runner
    cfg = tmp_path / "c.yaml"
    cfg.write_text("""
dids:
  - {id: "0xF190", data_length: 17, access: [read]}
jobs:
  j:
    on_failure: continue
    steps:
      - {action: session, value: programming}
      - {action: security_access, level: 1}
      - {action: transfer_data, file: fw.bin, memory_address: "0x0"}
      - {action: request_transfer_exit}
""")
    monkeypatch.setattr("sys.argv", ["testlab-run", "--config", str(cfg), "--job", "j", "--virtual"])
    runner.main()
    out = capsys.readouterr().out
    assert "WARN" in out and "j.steps[3] (request_transfer_exit) after steps[2]" in out
    assert "[04/04]" in out
