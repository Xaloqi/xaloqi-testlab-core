# Xaloqi TestLab Core

## Run UDS tests without an ECU.

[![CI](https://github.com/Xaloqi/xaloqi-testlab-core/actions/workflows/ci.yml/badge.svg)](https://github.com/Xaloqi/xaloqi-testlab-core/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/Xaloqi/xaloqi-testlab-core/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/xaloqi-tester.svg?cacheSeconds=3600&v=1.9.0)](https://pypi.org/project/xaloqi-tester/)

**Free, open-source Python UDS (ISO 14229) client, ECU simulator, and
campaign runner.** No hardware. No CAN interface. No commercial diagnostic
tool required.

```bash
pipx run --spec xaloqi-tester xaloqi-sim --demo
```

That's it. The command starts an in-process simulated ECU and runs a real
UDS conversation against it: session control, VIN read, AES-CMAC
SecurityAccess unlock, a security-gated DID read, DTC read — the same
protocol traffic a real bench would see.

Or install it:

```bash
pip install xaloqi-tester
xaloqi-sim --demo
```

> **Build diagnostics?** → [Xaloqi EDS](https://github.com/Xaloqi/EDS) —
> generate production UDS implementations for Zephyr and FreeRTOS.
> **Test diagnostics?** You're in the right place.

![Xaloqi TestLab Core demo — pipx run --spec xaloqi-tester xaloqi-sim --demo, showing a real UDS conversation: VIN read, extended session, AES-CMAC SecurityAccess unlock, a security-gated DID read, and a DTC read, ending "All exchanges OK."](https://raw.githubusercontent.com/Xaloqi/xaloqi-testlab-core/main/docs/assets/testlab-demo.gif)

*Recorded from the actual published package — not a mockup. Command and
output are real; only the reveal pacing of the (near-instantaneous) result
lines was adjusted for legibility.*

---

## Why TestLab?

Exercising UDS normally means an ECU on the bench, a CAN interface, a
diagnostic tool, and hand-maintained test scripts. TestLab Core gives you a
test environment before any of that exists:

```text
your test campaign (YAML)
          │
          ▼
   ┌────────────────┐
   │  TestLab Core   │
   │  UDS client     │
   │  campaign runner│
   │  ECU simulator  │
   └────────┬────────┘
            │
            ▼
       virtual ECU
      — no hardware —
```

The same campaign YAML runs against the simulator locally and in CI, then
against real hardware unmodified once you add
[Xaloqi TestLab Pro](https://xaloqi.com/testlab).

---

## Run a full campaign against it

The config and campaign it uses are bundled with the package, so this works
right after `pip install xaloqi-tester`:

```bash
EX=$(python3 -c "import os, xaloqi.examples; print(os.path.dirname(xaloqi.examples.__file__))")
testlab-run --config "$EX/testlab_config.yaml" \
            --campaign "$EX/campaigns/standalone_validation.yaml" \
            --job basic_validation --virtual --json reports/run.json
testlab analyze --results reports/run.json
```

`campaigns/*.yaml` define test jobs — session control, SecurityAccess,
DID/memory read-write, DTC handling, firmware transfer, expected NRCs,
variable capture/interpolation — as data, not code. `--virtual` runs them
against the built-in simulator, built from the DIDs, routines and DTCs of the
`--config` you pass (since 1.7.0; the first line of the run names the source).

## What the simulated ECU does, and where it differs

`--virtual` answers like an [EDS](https://github.com/Xaloqi/EDS) ECU for the
rules a campaign most often checks. A service that is refused on the ECU is
refused here, with the same NRC:

- **Session and SecurityAccess gates** of every service in EDS's default
  access table (for example `0x2E` needs an extended or programming session
  *and* an unlocked level 1: `7F 2E 7F` / `7F 2E 33`). Unlocking level 2 does not
  unlock level 1; every session change relocks.
- **Session transitions**, request length (`0x13`), sub-function (`0x12`) and
  the suppress-positive-response bit.
- **Sequences**: a key without a seed (`0x24`), `0x36`/`0x37` without `0x34`,
  block counters (`0x73`), a second `0x34` (`0x22`), a block over the
  `0x34` answer's maxNumberOfBlockLength (`0x0102`, 256 data bytes: `0x13`).
- **The SecurityAccess attempt counter**: the third wrong key is `0x36` and
  starts a 10 s delay, during which a seed request is `0x37` and a key `0x24`.
  A session change or ECUReset does not reset it; a good key does.
- **ReadDTCInformation (`0x19`)**: the sub-functions EDS serves (01–04, 06–0E,
  14, 15; 16 and 1A when the config has extended-data records; 55 with a
  WWH-OBD functional group), each with its exact request length.

These answers are checked against the compiled EDS stack in this project's
tests, so they cannot drift silently.

Differences you should know about:

- **DIDs, routines and DTCs are your config's** when `--config` has a `dids:`
  list (an EDS `diagnostics_config.yaml`, or a standalone `testlab_config.yaml`):
  unknown or read-only DIDs, a session that is too low, a wrong data length, a
  missing SecurityAccess level, a value outside `write_range` and routine
  sub-functions are refused as the stack refuses them; the stack's own DIDs
  (`0xF186` active session, `0xFF00` UDS version) answer; every configured DTC
  is reported with status `0x50` (not tested since the last clear); periodic
  (`0xF2xx`) and `io_control` DIDs answer `0x2A` / `0x2F`.
  `--sim-description eds_description.json` (EDS codegen `--description`) builds
  the same from the description, with the ECU's own service table: a service
  it does not list is `0x11`. A UDS `--virtual` run needs one of the two: a
  config without `dids:` stops with an error naming `dids:` and `--sim-description`
  (`--sim-builtin` and the fallback were removed in 1.8.0). A config with
  `ecu.transport: sovd` builds no UDS model.
- **The SecurityAccess seed is fixed** (`47 AB 09 BB`), so a campaign that replays
  a recorded key stays deterministic. An EDS ECU sends a fresh seed each time (and
  an all-zero seed when the level is already unlocked, which the simulator also
  does). A check for seed freshness or key replay needs the real ECU.
- **Session `0x04` (safety)** is off, as on an EDS ECU that has not enabled it.
- **No periodic data is sent**: `0x2A` subscribes the config's periodic DIDs and
  answers `6A`, but no periodic frame follows. `0x2F` answers the DID's current
  value as its controlStatusRecord; the real one is your application's.
- **No DTC is ever set, and no snapshot or extended data is stored**: records
  the config declares are answered as "supported, nothing stored".
- **Memory services** (`0x23`, `0x3D`, `0x35`) use a 4 KiB region at `0x08020000`;
  `0x34` takes any address, because the memory map is your ECU's.

## What's in core (Apache-2.0)

- **UDS client** (`xaloqi.tester.UdsTester`) — async and sync, all major UDS
  services including 0x27 SecurityAccess (AES-CMAC) and the
  0x34/0x35/0x36/0x37 firmware up/download sequence. ISO-TP multi-frame
  sends honour the ECU's real Flow Control: BlockSize, STmin (both the
  millisecond and the 100–900us encodings), WAIT with a bounded WFTmax,
  and OVERFLOW.
- **VirtualBus** — the in-process transport and the **simulated ECU**
  (`xaloqi.sim`, also the `xaloqi-sim` command).
- **Campaign runner** (`testlab-run`) — 20 UDS actions, `expect_nrc`,
  variable capture/interpolation, JSON output (schema shared with the
  Xaloqi EDS diagnostics stack, so the same result format works with
  either).
- **`testlab analyze`** — terminal summary of a run's JSON results.
- **`xaloqi.tester.conformance`** — byte-exact ISO-TP/UDS-SID/DoIP
  conformance vectors, ported from the udsoncan/can-isotp/python-doipclient
  test suites, plus a runner that judges `==` on bytes. The CAN suites run
  over SocketCAN with the python-can binding shipped in the package
  (`pip install "xaloqi-tester[can]"`, then
  `python3 -m xaloqi.tester.conformance isotp --interface vcan0 ...`), or over
  your own stack: implement `CanBus`'s two methods and pass `--bindings-dir`.
  See `xaloqi/tester/conformance/README.md` for what a pass asserts and
  what it refuses to claim — it is a measuring stick, not a certification.

Core is licensed under **Apache-2.0** — use it for learning UDS, local
diagnostic development, virtual ECU testing, campaign development,
automated CI validation, and building your own integrations.

---

## How this compares to udsoncan, python-can and can-isotp

If you are doing UDS in Python, you have almost certainly found the
established stack: **[python-can](https://github.com/hardbyte/python-can)**
(the CAN bus layer) + **[can-isotp](https://github.com/pylessard/python-can-isotp)**
(ISO 15765-2 transport) + **[udsoncan](https://github.com/pylessard/python-udsoncan)**
(the ISO 14229 client). They are good, mature libraries and this project
does not try to replace them.

They answer a different question. That stack is a **client**, and the thing
that answers it is yours to supply. TestLab Core is a **test harness** — a
campaign runner plus a stateful ECU simulator, so you can write and run tests
before any hardware does.

> **Corrected 2026-10-13.** This section previously said the stack *"needs a real
> ECU"*. That was wrong, and udsoncan's author told us so: he built it for
> testing. The connection layer is pluggable — `SocketConnection` and
> `QueueConnection` for inter- and intra-process use — and `can-isotp` takes a
> custom lower layer, `python-can` has a loopback mode, and Linux has `vcan`.
> Four loopback points, so the stack validates from the application layer down to
> the link layer with or without hardware. The real difference is narrower than we
> wrote it: what it does not ship is a *stateful responder*.

| | udsoncan + python-can + can-isotp | TestLab Core |
|---|---|---|
| **What it is** | UDS client library stack | Campaign runner + simulated ECU |
| **Something that answers you** | **You supply it.** Testing without hardware is well supported — pluggable connections, `can-isotp` custom lower layer, `python-can` loopback, Linux `vcan`. What is not shipped is a stateful responder; `FakeConnection` replays a 2-entry static dict | Stateful simulator: sessions, SecurityAccess seed/key (AES-CMAC), DTCs, NRCs |
| **Real CAN / DoIP hardware** | **Yes, free** — socketcan, J2534, and every python-can interface | **Not in core.** Core is virtual-transport only; real transports are [Pro](https://xaloqi.com/testlab) |
| **Raw UDS service coverage** | **Broader** — 27 services, 91 client methods, incl. the full ReadDTCInformation subfunction set, 0x29 Authentication, DynamicallyDefineDataIdentifier | Focused on the ~20 actions a validation campaign uses |
| **How you express a test** | Write Python | Declarative YAML campaign |
| **Pass/fail + timing report** | Build it yourself | Built in (`testlab-run`, `testlab analyze`, JSON out) |
| **Time to first result** | A CAN interface and an ECU — or write your own responder | `pip install xaloqi-tester && xaloqi-sim --demo` |
| **License** | MIT (udsoncan, can-isotp), **LGPL-3.0-only** (python-can) | Apache-2.0 |

### Use udsoncan instead when

- You have hardware on the bench **now** and want to drive it for free —
  core's real transports are a paid tier, theirs are not.
- You need UDS services outside a validation campaign's usual set —
  `ResponseOnEvent`, `RequestFileTransfer`, the deeper
  `ReadDTCInformation` subfunctions, `LinkControl`.
- You are building an application that happens to speak UDS, rather than
  running repeatable tests against an ECU.

### Use TestLab Core instead when

- The ECU does not exist yet, or the bench is occupied, and you still want
  to write and run the tests.
- You want the tests to run in CI on every commit, with no hardware and no
  self-hosted runner.
- You want tests as reviewable YAML with a pass/fail report, rather than a
  growing pile of scripts.

They also compose. Nothing stops you developing campaigns against the
simulator here and driving real hardware with udsoncan — the JSON result
schema is documented, and the same campaign YAML runs unmodified on real
transports if you later move to Pro.

> Comparison verified 2026-09-04 against udsoncan 1.26.1, python-can 4.6.1,
> can-isotp 2.0.7 and xaloqi-tester 1.5.2, by installing each from PyPI and
> inspecting the actual APIs — not from documentation. If something here is
> out of date or wrong,
> [open an issue](https://github.com/Xaloqi/xaloqi-testlab-core/issues) and
> it will be corrected.

---

## Use it in CI

A virtual ECU is useful in CI precisely because the test doesn't depend on
a bench being available. A minimal GitHub Actions job:

```yaml
name: UDS tests
on: [push, pull_request]
jobs:
  uds:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install xaloqi-tester
      - run: |
          # The bundled example; point these at your own config and campaign.
          EX=$(python3 -c "import os, xaloqi.examples; print(os.path.dirname(xaloqi.examples.__file__))")
          mkdir -p reports
          testlab-run --config "$EX/testlab_config.yaml" \
            --campaign "$EX/campaigns/standalone_validation.yaml" \
            --job basic_validation --virtual --json reports/run.json
      - run: testlab analyze --results reports/run.json
```

Repeatable diagnostic tests on every push and pull request, no ECU hardware
allocated to the CI runner.

### JUnit XML for the CI's test view

`--junit FILE` writes the run as JUnit XML, which CI systems show as test
results: one `testsuite` per job (`<campaign>.<job>`), one `testcase` per step
(`NN <step>`, with the step's time). A failed step carries a `<failure>` with
its message and the request/response bytes; a step not executed, or never
reached after an `on_failure: abort` stop, is `<skipped>`. The file follows the
Ant JUnit schema (`tests/fixtures/junit/JUnit.xsd`).

```yaml
      - run: |
          testlab-run --config "$EX/testlab_config.yaml" \
            --campaign "$EX/campaigns/standalone_validation.yaml" \
            --all --virtual --junit reports/junit.xml
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: uds-junit
          path: reports/junit.xml
```

Any JUnit reader can take it from there, for example a test-report action.

---

## Learn by doing

| Recipe | What you'll prove | Hardware |
|---|---|---|
| [SecurityAccess](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/security_access) | Protected resources stay locked until UDS `0x27` unlock | None |
| [GitHub Actions](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/github_actions) | Run UDS regression tests on every PR | None |
| [Negative responses](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/negative_responses) | Assert the ECU *rejects* what it should, with the right NRC | None |
| [DTCs](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/dtcs) | Read, clear and re-read Diagnostic Trouble Codes (`0x19` / `0x14`) | None |
| [Periodic data](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/periodic) | Check what a `0x2A` subscription pushes: count, interval and payload at the three rates | None (SocketCAN, Pro, for the real firmware) |
| [Firmware download](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/firmware_download) | Exercise the `0x34` → `0x36` → `0x37` programming flow | None |
| [DoIP](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/doip) | Move the same UDS testing model to Automotive Ethernet | DoIP endpoint (Pro) for real-network testing |
| [Sample report](https://github.com/Xaloqi/xaloqi-testlab-core/tree/main/examples/report_sample) | See the HTML and JSON report of a virtual campaign on `basic_ecu`, before you install anything | None |

**Start here:** `pipx run --spec xaloqi-tester xaloqi-sim --demo`

Every recipe above is run and verified against the real published package
before being committed — not just described.

## Try the examples

The config and campaigns are meant to be changed, not just run. Clone this
repository (`git clone https://github.com/Xaloqi/xaloqi-testlab-core`) and
work from its root:

```text
examples/diagnostics_config.yaml
campaigns/standalone_validation.yaml
campaigns/basic_validation.yaml
testlab_config.yaml
```

Run the bundled campaign first:

```bash
testlab-run --config testlab_config.yaml \
            --campaign campaigns/standalone_validation.yaml \
            --job basic_validation --virtual
```

Then fork this repository and adapt it to your own ECU: change a DID or
expected value, add an expected NRC, add another diagnostic step, run it
locally, then put it in CI. If you build a useful campaign for a common ECU
workflow, contributions are welcome.

---

## Cross-implementation tested, not just self-tested

[Xaloqi Compatibility Tests](https://github.com/Xaloqi/xaloqi-compatibility-tests)
runs the same UDS campaign against every combination of transport (CAN,
DoIP) and RTOS (Zephyr, FreeRTOS) `Xaloqi EDS` ships examples for, using
`xaloqi-tester`'s Python client against EDS's C runtime — a genuine
cross-language, cross-implementation check, not two halves of one
codebase validating each other. **Honestly:** the virtual-ECU check
there is green and reproducible by anyone with no license; the
real-transport matrix is still being wired up (tracked openly at
[xaloqi-compatibility-tests#2](https://github.com/Xaloqi/xaloqi-compatibility-tests/issues/2),
including [EDS#230](https://github.com/Xaloqi/EDS/issues/230) — EDS's own
`DoIP Integration` CI job currently skips this exact check rather than
proving it).

The clearest instance of this today is
[Xaloqi/Zephyr-Reference-ECU](https://github.com/Xaloqi/Zephyr-Reference-ECU)
— a complete body-control-module application built on EDS, not a toy
example: real NUCLEO-H753ZI hardware, CAN and DoIP transports, MCUboot
secure boot. Its `native_sim` build is runnable end-to-end against
`xaloqi-tester`'s free `--virtual` campaign, no license required.

A different, narrower kind of cross-implementation check lives in
`xaloqi.tester.conformance` (above): fixed, independently-sourced byte
vectors judged against *any* `CanBus` you point them at, not specifically
EDS. Point them at your own stack to check it, not just ours.

## Build → Test with Xaloqi

TestLab is the **test** side of the Xaloqi workflow. [Xaloqi EDS](https://github.com/Xaloqi/EDS)
is the **build** side — generate production ISO 14229 diagnostics for
Zephyr and FreeRTOS from YAML.

```text
diagnostics_config.yaml
          │
          ▼
   ┌──────────────┐
   │  Xaloqi EDS  │  BUILD
   └──────┬───────┘
          │ generated ECU diagnostics
          ▼
   ┌──────────────┐
   │   TestLab    │  TEST
   └──────────────┘
          │
          ▼
  virtual ECU / CI / real hardware
```

Need to implement ISO 14229 diagnostics on Zephyr or FreeRTOS? →
[Xaloqi EDS](https://github.com/Xaloqi/EDS). Already have an ECU and need
to test it? Stay here.

---

## What's in Pro

Real transports (SocketCAN, PCAN/Kvaser, DoIP, SOME/IP), the SOVD client,
multi-ECU workspace mode, RTOS comparison, HTML reports/trends/dashboard,
and AI-assisted failure analysis are part of
[Xaloqi TestLab Pro](https://xaloqi.com/testlab) — installed as an additional wheel
alongside this package. Core discovers Pro automatically through Python
entry points: install Pro and every `testlab` command and campaign action
above works unchanged, plus the paid ones. Without Pro installed, a paid
transport, action, or subcommand fails with one clear message telling you
what it needs.

## Installing from source

```bash
git clone https://github.com/Xaloqi/xaloqi-testlab-core
cd xaloqi-testlab-core
pip install -e ".[dev]"
pytest tests/ -v
```

## Who is this for?

Automotive ECUs, software-defined vehicles, battery management systems,
motor controllers, gateways, embedded controllers, diagnostic bootloaders,
Zephyr or FreeRTOS projects, CI pipelines for embedded software — and
learning ISO 14229 without buying hardware first.

## Contributing

See [CONTRIBUTING.md](https://github.com/Xaloqi/xaloqi-testlab-core/blob/main/CONTRIBUTING.md). If you've built something with
TestLab, opening a discussion or linking your project helps us understand
which workflows deserve more attention. Found a security issue? See
[SECURITY.md](https://github.com/Xaloqi/xaloqi-testlab-core/blob/main/SECURITY.md) — please don't open a public issue for it.

## License

Apache License 2.0 — see [LICENSE](https://github.com/Xaloqi/xaloqi-testlab-core/blob/main/LICENSE).

---

If TestLab saved you from setting up a bench just to exercise a UDS flow,
consider starring the repository. More usefully: fork it, change a
campaign, and make it test your ECU.

**Build diagnostics:** [Xaloqi EDS](https://github.com/Xaloqi/EDS) ·
**Test diagnostics:** Xaloqi TestLab Core ·
**Commercial tooling:** [xaloqi.com/testlab](https://xaloqi.com/testlab)
