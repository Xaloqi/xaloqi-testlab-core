# See a TestLab report without installing anything

[`report.html`](report.html) and [`report.json`](report.json) are the report of a real campaign: ten UDS steps against
the built-in virtual ECU, built from the configuration of the Xaloqi EDS `basic_ecu` example. Open the HTML file in a
browser. It is self-contained and needs no network, no tool and no licence key.

The steps are in [`campaign.yaml`](campaign.yaml): extended session, SecurityAccess unlock, three DID reads, a DTC read,
clear and re-read, a read of an unknown DID that must be refused with NRC 0x31, and a return to the default session.

## What is in the files

- `report.json` is the runner's result file (`testlab-run --json`, schema version 1): per step the request and response
  bytes, the NRC if any, and the verdict.
- `report.html` is what `testlab report` renders from that file.

## What was fixed to keep the files reproducible

Timestamps and durations differ on every run, so they are set to `2026-01-01T00:00:00Z` and `0`. Nothing else is edited:
the requests, responses and verdicts are those of the run. The files also carry the version that produced them.

## Run the campaign yourself

From the root of this repository:

```bash
pip install xaloqi-tester
testlab-run --config tests/fixtures/basic_ecu_diagnostics_config.yaml \
  --campaign examples/report_sample/campaign.yaml \
  --job basic_ecu_regression --virtual --sim-from-config \
  --json reports/run.json
testlab analyze --results reports/run.json
```

`testlab analyze` is part of the free package. The HTML report (`testlab report`) is part of `xaloqi-tester-pro`.

## How the sample is kept current

CI regenerates both files with [`generate.py`](generate.py) on every push and fails if they differ from the committed
ones (the version number is ignored). After a change that alters a step, a response or the report layout, regenerate
from the repository root (`core/` in the private repository) and commit the result:

```bash
python3 examples/report_sample/generate.py
```
