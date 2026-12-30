# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""JUnit XML export of a campaign run (`testlab-run --junit FILE`).

CI systems show test results from JUnit XML. The layout follows the Ant JUnit
schema (the one most CI report readers accept):

    <testsuites>
      <testsuite name=<campaign>.<job>>      one per job run
        <testcase classname=<campaign>.<job>
                  name="NN <step label>"      one per step of the job
                  time=<seconds>>
          <failure message=...>              the step failed
          <skipped message=...>              not executed (SOVD no-op), or not
                                             run because the job aborted earlier

`<campaign>` is the campaign file's stem (or the config's, when the jobs come
from --config). Steps after an `on_failure: abort` stop are listed as skipped,
so a job's test count is its step count on every run.

Standard library only.
"""
from __future__ import annotations

import socket
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional


def _seconds(ms: float) -> str:
    return f"{max(ms, 0.0) / 1000.0:.3f}"


def _timestamp(iso: str) -> str:
    """Ant's schema takes a local date-time without zone or fraction."""
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _detail(step) -> str:
    lines = []
    if step.request_pdu:
        lines.append(f"request:  {step.request_pdu}")
    if step.response_pdu:
        lines.append(f"response: {step.response_pdu}")
    if step.nrc is not None:
        lines.append(f"NRC 0x{step.nrc:02X} {step.nrc_name or ''}".rstrip())
    return "\n".join(lines)


def build_junit(
    results: Iterable,
    jobs: Dict[str, dict],
    campaign_id: str,
    label: Callable[[dict], str],
    hostname: Optional[str] = None,
) -> ET.ElementTree:
    """Build the JUnit tree from the runner's JobResult list.

    `jobs` is the campaign's `jobs:` mapping, for the steps a job never reached.
    `label(step_def)` names a step as the runner's console does.
    """
    host = hostname or socket.gethostname() or "localhost"
    # Ant's schema allows no attributes on <testsuites>: totals live per suite.
    root = ET.Element("testsuites")
    for n, job in enumerate(results):
        suite_name = f"{campaign_id}.{job.job_name}"
        step_defs: List[dict] = list((jobs.get(job.job_name) or {}).get("steps") or [])
        suite = ET.SubElement(root, "testsuite", name=suite_name, package=campaign_id,
                              id=str(n), timestamp=_timestamp(job.started_at), hostname=host)
        props = ET.SubElement(suite, "properties")
        for k, v in (("config", job.config_path or ""), ("ecu_name", job.ecu_name or ""),
                     ("ecu_version", job.ecu_version or ""), ("summary", job.summary)):
            ET.SubElement(props, "property", name=k, value=str(v))

        counts = {"tests": 0, "failures": 0, "skipped": 0}
        ran = {s.index: s for s in job.steps}
        aborted_at = None
        if not job.success and job.steps and not job.steps[-1].success:
            aborted_at = job.steps[-1].index
        last = max(len(step_defs), max(ran, default=0))
        for idx in range(1, last + 1):
            step = ran.get(idx)
            step_def = step_defs[idx - 1] if idx <= len(step_defs) else {"action": step.action}
            case = ET.SubElement(suite, "testcase", classname=suite_name,
                                 name=f"{idx:02d} {label(step_def)}",
                                 time=_seconds(step.duration_ms if step else 0.0))
            counts["tests"] += 1
            if step is None:
                ET.SubElement(case, "skipped",
                              message=f"not run: job aborted at step {aborted_at:02d}"
                              if aborted_at else "not run")
                counts["skipped"] += 1
            elif step.skipped:
                ET.SubElement(case, "skipped", message=step.error or "not executed")
                counts["skipped"] += 1
            elif not step.success:
                fail = ET.SubElement(case, "failure", message=step.error or "step failed",
                                     type="StepFailed" if step.nrc is None else "NegativeResponse")
                fail.text = _detail(step)
                counts["failures"] += 1
        ET.SubElement(suite, "system-out").text = ""
        ET.SubElement(suite, "system-err").text = ""
        suite.set("tests", str(counts["tests"]))
        suite.set("failures", str(counts["failures"]))
        suite.set("errors", "0")
        suite.set("skipped", str(counts["skipped"]))
        suite.set("time", _seconds(job.duration_ms))
    return ET.ElementTree(root)


def write_junit(path: str, results, jobs: Dict[str, dict], campaign_id: str,
                label: Callable[[dict], str]) -> None:
    tree = build_junit(results, jobs, campaign_id, label)
    ET.indent(tree)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tree.write(out, encoding="UTF-8", xml_declaration=True)
