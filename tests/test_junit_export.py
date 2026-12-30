# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""`testlab-run --junit FILE` writes JUnit XML that the Ant JUnit schema accepts (TestLab#172).

The schema is the Apache-2.0 Ant JUnit XSD under tests/fixtures/junit/ (its
README cites the source). One testsuite per job, one testcase per step; a failed
step carries a <failure> with the step's message, a step never reached after an
abort is <skipped>.
"""
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from lxml import etree

import xaloqi.examples
from xaloqi import runner
from xaloqi.junit import build_junit
from xaloqi.runner import CampaignExecutor, JobResult, StepResult

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "junit"
_SCHEMA = etree.XMLSchema(etree.parse(str(_FIXTURES / "JUnit.xsd")))
_CONFIG = Path(xaloqi.examples.__file__).parent / "testlab_config.yaml"

_CAMPAIGN = """\
jobs:
  passes:
    steps:
      - action: tester_present
      - action: session
        value: extended
      - action: read_did
        did: "0xF190"
  stops:
    on_failure: abort
    steps:
      - action: tester_present
      - action: read_did
        did: "0xF190"
        expect_nrc: "0x31"
      - action: session
        value: default
"""


def _run(tmp_path, monkeypatch) -> etree._ElementTree:
    campaign = tmp_path / "my_campaign.yaml"
    campaign.write_text(_CAMPAIGN)
    out = tmp_path / "out" / "junit.xml"
    monkeypatch.setattr(sys, "argv", ["testlab-run", "--config", str(_CONFIG),
                                      "--campaign", str(campaign), "--all", "--virtual",
                                      "--junit", str(out)])
    assert runner.main() == 1          # the `stops` job fails
    return etree.parse(str(out))


def _assert_valid(doc) -> None:
    assert _SCHEMA.validate(doc), str(_SCHEMA.error_log)


def test_junit_output_validates_against_the_ant_schema(tmp_path, monkeypatch):
    _assert_valid(_run(tmp_path, monkeypatch))


def test_one_suite_per_job_one_case_per_step(tmp_path, monkeypatch):
    doc = _run(tmp_path, monkeypatch)
    suites = doc.findall("testsuite")
    assert [s.get("name") for s in suites] == ["my_campaign.passes", "my_campaign.stops"]
    ok, stops = suites
    assert (ok.get("tests"), ok.get("failures"), ok.get("skipped")) == ("3", "0", "0")
    assert [c.get("name") for c in ok.findall("testcase")] == [
        "01 tester_present", "02 session(extended)", "03 read_did(0xF190)"]
    assert {c.get("classname") for c in ok.findall("testcase")} == {"my_campaign.passes"}

    assert (stops.get("tests"), stops.get("failures"), stops.get("skipped")) == ("3", "1", "1")
    cases = stops.findall("testcase")
    fail = cases[1].find("failure")
    assert fail is not None and "Expected NRC 0x31" in fail.get("message")
    assert "request:" in fail.text
    skipped = cases[2].find("skipped")
    assert skipped is not None and skipped.get("message") == "not run: job aborted at step 02"
    assert cases[0].find("failure") is None and cases[0].find("skipped") is None


def test_not_executed_step_is_skipped_and_valid():
    step = StepResult(index=1, action="sovd_read", params={}, success=True, skipped=True,
                      error="not applicable on this transport", duration_ms=2.0)
    job = JobResult(schema_version=1, job_name="j", config_path="c.yaml", ecu_name="E",
                    ecu_version="", started_at="2026-12-30T10:00:00.123456+00:00",
                    finished_at="2026-12-30T10:00:01+00:00", duration_ms=2.5, success=True,
                    steps=[step], variables={}, summary="0/1 steps passed, 1 skipped")
    tree = build_junit([job], {"j": {"steps": [{"action": "sovd_read"}]}}, "camp",
                       CampaignExecutor._step_label, hostname="ci")
    doc = etree.fromstring(ET.tostring(tree.getroot()))
    _assert_valid(etree.ElementTree(doc))
    assert doc.find("testsuite").get("timestamp") == "2026-12-30T10:00:00"
    case = doc.find("testsuite/testcase")
    assert (case.get("name"), case.get("time")) == ("01 sovd_read", "0.002")
    assert case.find("skipped").get("message") == "not applicable on this transport"
