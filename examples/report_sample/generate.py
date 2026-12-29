#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Regenerate (or verify) the sample report in this directory.

Runs campaign.yaml against the built-in virtual ECU, built from the EDS
basic_ecu example's diagnostics_config.yaml, then renders the HTML report from
the JSON results.

    python3 examples/report_sample/generate.py           # rewrite the two files
    python3 examples/report_sample/generate.py --check   # exit 1 if they are stale

Run it from the repository root (the directory that holds examples/ and
tests/). Two things in a run are not reproducible, so they are fixed: every
timestamp is set to 2026-01-01T00:00:00Z and every duration to 0, which the
README says. Nothing else is edited. The version that produced the files is
left in them and ignored by --check, so a release does not turn CI red.

Rendering the HTML is done by `testlab report`, which is part of
xaloqi-tester-pro. This script is for the maintainers' CI, which has it; a
reader of the sample needs neither it nor a licence key.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CONFIG = "tests/fixtures/basic_ecu_diagnostics_config.yaml"
CAMPAIGN = "examples/report_sample/campaign.yaml"
JOB = "basic_ecu_regression"
FIXED_TS = "2026-01-01T00:00:00+00:00"
FIXED_HTML_TS = "2026-01-01 00:00 UTC"
OUT_JSON = HERE / "report.json"
OUT_HTML = HERE / "report.html"

_VERSION_RES = (
    (re.compile(r'("runner_version": ")[^"]*(")'), r"\g<1><version>\g<2>"),
    (re.compile(r"(testlab\.py v)[0-9A-Za-z.+-]+"), r"\g<1><version>"),
)


def _fix_run(obj):
    """Fix the non-reproducible fields in a result tree, in place."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("generated_at", "started_at", "finished_at"):
                obj[k] = FIXED_TS
            elif k == "duration_ms":
                obj[k] = 0
            else:
                _fix_run(v)
    elif isinstance(obj, list):
        for v in obj:
            _fix_run(v)


def build(tmp: Path) -> tuple[str, str]:
    raw = tmp / "raw.json"
    run = subprocess.run(
        [sys.executable, "-m", "xaloqi.runner", "--config", CONFIG,
         "--campaign", CAMPAIGN, "--job", JOB, "--virtual", "--sim-from-config",
         "--json", str(raw)],
        cwd=ROOT, capture_output=True, text=True)
    if run.returncode != 0 or not raw.exists():
        sys.exit(f"campaign failed (rc={run.returncode}):\n{run.stdout}\n{run.stderr}")
    data = json.loads(raw.read_text())
    _fix_run(data)
    json_text = json.dumps(data, indent=2) + "\n"
    raw.write_text(json_text)

    html_path = tmp / "report.html"
    rep = subprocess.run(
        [sys.executable, "-m", "xaloqi.testlab", "report", "--results", str(raw),
         "--out", str(html_path)],
        cwd=ROOT, capture_output=True, text=True)
    if rep.returncode != 0 or not html_path.exists():
        sys.exit(f"testlab report failed (rc={rep.returncode}):\n{rep.stdout}\n{rep.stderr}")
    html = re.sub(r"(Generated: )\d{4}-\d\d-\d\d \d\d:\d\d UTC", r"\g<1>" + FIXED_HTML_TS,
                  html_path.read_text(encoding="utf-8"))
    return json_text, html


def _masked(text: str) -> str:
    for rx, sub in _VERSION_RES:
        text = rx.sub(sub, text)
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed files are stale")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as t:
        json_text, html = build(Path(t))
    new = {OUT_JSON: json_text, OUT_HTML: html}
    if not args.check:
        for path, text in new.items():
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
        return 0
    stale = False
    for path, text in new.items():
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        if _masked(old) != _masked(text):
            stale = True
            print(f"STALE: {path.relative_to(ROOT)}", file=sys.stderr)
            diff = difflib.unified_diff(_masked(old).splitlines(), _masked(text).splitlines(),
                                        "committed", "regenerated", lineterm="", n=1)
            for i, line in enumerate(diff):
                if i >= 40:
                    print("  ...", file=sys.stderr)
                    break
                print(line, file=sys.stderr)
    if stale:
        print("Regenerate: python3 examples/report_sample/generate.py  (from core/), then commit.",
              file=sys.stderr)
        return 1
    print("report_sample is current.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
