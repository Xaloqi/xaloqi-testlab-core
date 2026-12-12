# xaloqi.tester.conformance

A UDS transport/service conformance vector corpus and a byte-exact judge.
Published to establish a neutral measuring stick for the OpenSOVD/CDA/SoDeV
ecosystem — not a product, and not a claim about any particular stack's
quality beyond exactly what each vector below asserts.

## What this is, in one sentence

Three suites of byte-exact vectors — ISO 15765-2 (ISO-TP), ISO 14229-1 (UDS
SID framing), ISO 13400-2 (DoIP) — each independently sourced from a
real-world open-source UDS toolchain's own test fixtures, plus a runner
that judges `==` on bytes. You bring the transport.

## Why "you bring the transport" is the design, not a limitation

The free, Apache-2.0 core of this package ships `CanBus` (raw CAN frame
send/recv) and `UdsTester` (complete-PDU request/response, over any
`CanBus` or message-oriented transport) — nothing in `xaloqi.tester.conformance`
depends on `xaloqi-tester-pro`'s real-hardware transports (SocketCAN, DoIP,
PCAN/Kvaser). Implement `CanBus`'s two methods against whatever you already
use to talk to your own stack — `python-can`, a raw socket, hardware you
already have working — and every suite here runs against it.
`xaloqi/tester/conformance/python_can_bus.py` is a real, runnable one,
shipped in the package and used by the CLI unless you pass
`--bindings-dir`, using `python-can` (LGPL-3.0-only, an optional extra
used as an ordinary dependency — not modified or redistributed) as a convenient
already-independent transport. Not to be confused with
`python-can-isotp`, a separate MIT-licensed project that uses `python-can`
as its own dependency and is the actual project the ISO-TP vectors below
were ported from.

This was a real decision, not a default: an earlier draft of this corpus
assumed it could lean on this package's own real transports, which turned
out not to exist in the free tier (they're `xaloqi-tester-pro`'s headline
differentiator). Giving a third party no choice but to either pay for a
transport or use ours would make this "a test suite with marketing
attached" — the outcome everyone involved explicitly wanted to avoid. The
fix: publish the vectors and a judge, require nothing but a transport
contract any serious implementer already satisfies by having a stack at
all.

## What a pass asserts, and what it refuses to claim

**A pass asserts, per vector:** this exact request, over this transport,
produced this exact response (or this exact absence/timing of one) — cited
to the independent upstream project each vector's `upstream` field names.

**This is not:**

- **An ISO conformance certification.** No suite here is a complete
  implementation of its ISO standard. Each suite's own `scope_note` and
  `not_ported` list (in `corpus/*.json`) name specific upstream behaviors
  deliberately not ported, and why.
- **A check on DID, DTC, or routine *content*.** Several vectors assert
  only the request/response *envelope* (echoed SID, sub-function, DID,
  length) — never what's inside. Each such vector's `description` says so.
- **A check on the SOVD layer.** Despite this corpus's origin as "the
  SOVD→UDS conformance harness," nothing here touches SOVD's HTTP API —
  that's a different claim, exercised instead by a real interop demo
  against a real SOVD gateway (see Xaloqi/EDS's
  `scripts/demo_can_sovd_cda_interop.sh`). Renamed for exactly this reason:
  a name promising a SOVD-layer check this corpus doesn't do would be
  worse than an unglamorous one that's accurate.
- **A safety case.** A byte-exact pass on these vectors is evidence of
  protocol mechanics, not a certification that a target is safe to deploy.

## requires_fixture — read this before a vector "fails" against your target

Several vectors assert against a *specific* test DID (`0x0001`), routine
(`0x0012`), DTC (`0x123456`), flow-control configuration
(`block_size`/`stmin_ms`), or DoIP logical addresses (entity `0x0001`,
tester `0x0E00`) that the original EDS C conformance test
registers as its own throwaway fixture — not a universal ISO requirement,
and not present in most real targets' production configuration. Each such
vector is tagged `"requires_fixture": true` with a `fixture_note` saying
exactly what's needed. Running one against a target that doesn't have that
fixture will correctly report a mismatch (often a legitimate
`requestOutOfRange` or `invalidKey`) — that is the target behaving
correctly, not a defect, and not what the vector is measuring in that
context.

The CLI skips them unless you pass `--include-fixture-dependent` (every
suite, DoIP included); the library's `run_*_suite()` functions run them
unless you pass `include_fixture_dependent=False`.

`examples/conformance_bindings/reference_uds_stub.py` (in a clone of this repository) registers exactly
these fixtures in ~250 lines of plain Python sharing no code with EDS,
specifically so every vector — including the five `requires_fixture` ones
— has somewhere real to run and pass. `tests/test_conformance.py`
runs the full 15-vector `uds_sid` suite against it.

## Suites

| Suite | Primitive needed | Vectors | requires_fixture |
|---|---|---|---|
| `isotp` | `CanBus.send()`/`recv()` (raw frames) | 7 | 6 |
| `uds_sid` | `UdsTester.raw_exchange()` (complete PDUs, any transport) | 15 | 5 |
| `doip` | `DoipRawProbe` (this package's one new primitive — raw TCP bytes) | 5 | 5 |

## The one new transport primitive: `DoipRawProbe`

DoIP vectors test the DoIP TCP header's own framing/addressing (routing
activation, diagnostic message ACK, alive check) — one level below a
complete UDS PDU, which is as far down as `UdsTester`'s message-oriented
path goes. No free transport here exposes that. `runner.DoipRawProbe` is
deliberately narrow: open a socket, write exactly these bytes, read up to
a timeout. No routing-activation lifecycle, no reconnection, no SOVD — a
conformance *probe*, not a transport for test campaigns. Use
`xaloqi-tester-pro`'s `DoipBus` for that; this package's free tier is not
trying to be a smaller version of it.

## Running it

```bash
# The CAN suites need python-can, an optional extra (the DoIP suite does not):
pip install "xaloqi-tester[can]"        # from PyPI
pip install -e ".[can]"                  # or from a clone of this repository

# Against your own stack, however you reach it:
python3 -m xaloqi.tester.conformance isotp --interface vcan0 --can-id 0x7E0
python3 -m xaloqi.tester.conformance uds-sid --interface vcan0 --rx-id 0x7E8 --tx-id 0x7E0
python3 -m xaloqi.tester.conformance doip --host 192.0.2.10 --port 13400

# Against real, unmodified EDS over a real vxcan pair (no sudo, Docker only
# -- reuses Xaloqi/EDS's own proven vxcan container pattern):
bash scripts/dogfood_against_eds.sh /path/to/EDS/checkout
```

The CAN suites use the python-can binding shipped in the package. To use
your own transport, write `can_frame_python_can.py` defining `PythonCanBus`
(a `CanBus`: `send()`, `recv()`, `close()`, constructed with `channel=`) in a
directory of your own and add `--bindings-dir <that directory>`;
`examples/conformance_bindings/can_frame_python_can.py` shows the contract.

## Verifying the corpus itself

`scripts/verify_conformance_corpus_bytes.py` mechanically cross-checks
every byte literal in `corpus/*.json` against the EDS C source it was
transcribed from, catching the transcription errors a mechanical check
can catch (byte sequences that exist as C literals in both places). It
cannot, and does not claim to, validate the editorial decision of *which*
vectors were ported, reimagined, or disclosed as not-portable — that's
reviewed by reading each vector's `description`, same as any other code.

## Behaviour suite (layer 2): ISO 14229-1 behaviour, per-stack profiles

The suites above check bytes. The `behaviour` suite checks what a server
*does*: session transitions and S3, the order of its negative responses,
suppressPosRspMsgIndicationBit, silence to functional requests, TesterPresent.
Each check drives a short exchange and judges every answer.

```bash
python3 -m xaloqi.tester.conformance behaviour --list
python3 -m xaloqi.tester.conformance behaviour --profile my_stack.yaml --interface vcan0
python3 -m xaloqi.tester.conformance behaviour --profile my_stack.yaml --interface vcan0 \
    --check BEH-SES-02 --json report.json
```

### The profile: no stack's data is built in

Every stack-specific fact comes from a YAML **profile** of one named, pinned
server configuration: its addresses, the sessions it offers and how to tell
them apart, a DID it serves, a security level and the key function that
answers its seeds, the DTCs it holds, the timing it declares. A field a check
needs and the profile leaves out makes that check **not configured**, never
a failure. `core/examples/conformance_profiles/` (in a clone of this
repository) holds a profile for Xaloqi EDS `examples/basic_ecu`; each profile
names the version it was written against and says where each value comes from. A project's own
profile of its stack takes precedence over one written by anyone else.

```yaml
profile_version: 1
stack: my stack
sample: examples/server            # the configuration this profile describes
tested: v1.2.3 (abc1234)
addressing: {physical_request_id: 0x7E0, response_id: 0x7E8, functional_request_id: 0x7DF}
sessions:
  served: true                     # false: the configuration does not serve 0x10
  default: 0x01
  non_default: [0x03, 0x02]        # entered from default; the first is used by S3 checks
  s3_ms: 5000
  default_refused_sid: 0x85        # served, but not in the default session
  probe:                           # tells the default session from non_default[0]
    request: "22 F1 87"
    in_default: "7F 22 31"         # byte prefixes
    in_non_default: "62 F1 87"
timing: {p2_ms: 50, p2_star_ms: 5000, tolerance_ms: 20}   # tolerance: tester + bus allowance
absent: {sid: 0xBA, did: 0x1234}   # identifiers the configuration does not serve
did: {id: 0xF190}
security:
  level: 0x01                      # the requestSeed sub-function
  session: 0x03
  key_function: "keys/my_key.py:key"   # or "package.module:key"
  key_params: {secret_file: "${PROFILE_DIR}/key.bin"}   # ${VAR} from the environment
  max_attempts: 3
  delay_ms: 10000
dtcs:
  codes: [0xC00100]
  availability_mask: 0xFF
  clear_session: 0x03              # where 0x14 is served, if not in default
  retested_after_clear: []         # DTCs a monitor sets again at once
pending:                           # a request answered with 0x78 before its final response
  request: "31 01 F0 F0"
  final_response: "71 01 F0 F0"    # prefix
  session: 0x03
reset: {sub_function: 0x01, returns_after_reset: true, recovery_ms: 1000}
not_applicable: {BEH-XXX-01: "why this check does not apply"}
```

The key function is the profile's own code: `key(level, seed, **key_params)
-> bytes`. No security algorithm is built into this package.

### What a behaviour result asserts

| Result | Meaning |
|---|---|
| pass | every step was answered as the cited clause asks |
| fail | a step was not; the report names the step, the bytes sent, expected and received, the transcript, and the command that reproduces it |
| not configured | the profile does not declare what the check needs: this configuration does not offer it |
| not applicable | the profile says, with its reason, that the check does not apply |

Every check cites the ISO 14229-1 clause it tests and summarises, in our own
words, what that clause asks (`--list` prints both). The summary is our
reading; the clause is the authority, and a check can be disputed by
pointing at it. A result describes **the observed behaviour of the named,
pinned configuration in the profile**, never what a stack "can" or "cannot"
do: another configuration of the same stack may answer differently.

**Security-relevant results are withheld unless you ask for them.** A check
marked security-relevant prints `WITHHELD` in place of pass or fail, and
leaves both out of the exit code and the JSON, unless you pass `--private`.
Keep `--private` output out of public logs: report a security failure to the
stack's maintainers privately, not in an issue.

**The security-access checks start from a locked level with no failed
attempts.** Run against one long-lived target, a check can inherit an
earlier check's unlock or delay. A check that finds its starting state wrong
reports `precondition not met` instead of judging the target. For a strict
result, run each check alone against a fresh target: every reproduce command
does exactly that.

Checks that reset the server run last. A native_sim target that ends on
ECUReset needs a fresh process for the next run, and a stack that keeps
security-access attempt counters in non-volatile memory should start each run
from fresh state.
