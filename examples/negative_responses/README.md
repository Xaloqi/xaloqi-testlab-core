# Test negative responses (NRCs) without an ECU

A diagnostic test suite that only checks the happy path proves very little.
The interesting half is whether the ECU **rejects** what it should, with the
**correct** negative response code.

This example asserts four rejections, then proves the same read succeeds
once its preconditions are met. Everything runs against the TestLab virtual
ECU, built from the DIDs in `testlab_config.yaml` — no hardware, no CAN
interface.

## Install

```bash
pip install xaloqi-tester
```

## Run

From the root of this repository:

```bash
testlab-run \
  --config testlab_config.yaml \
  --campaign examples/negative_responses/campaign.yaml \
  --job negative_responses \
  --virtual
```

```text
  virtual ECU: DIDs and routines from testlab_config.yaml
  ...
  [01/09] read_did(0xDEAD)                   → OK           (0 ms)
  [02/09] read_did(0xF187)                   → OK           (0 ms)
  [03/09] security_access(level=1)           → OK           (0 ms)
  [04/09] session(extended)                  → OK           (0 ms)
  [05/09] read_did(0xF187)                   → OK           (0 ms)
  [06/09] security_access(level=1)           → OK           (19 ms)
  [07/09] read_did(0xF187)                   → OK           (0 ms)
  [08/09] assert                             → OK           (0 ms)
  [09/09] session(default)                   → OK           (0 ms)

  Result:  PASS
  Steps:   9/9 steps passed
```

Steps 1, 2, 3 and 5 are **rejections**. They report `OK` because the ECU
returned exactly the negative response the campaign demanded — `expect_nrc`
inverts the pass condition for that step.

## The four rejections

| Step | Request | Expected NRC | Why |
|---|---|---|---|
| 1 | `read_did(0xDEAD)` | `0x31` `requestOutOfRange` | The identifier does not exist on this ECU |
| 2 | `read_did(0xF187)` in the default session | `0x31` `requestOutOfRange` | `0xF187` is declared `min_session: extended`. The session is checked before security, so the DID is "not supported in the active session", not "locked" |
| 3 | `security_access(level=1)` in the default session | `0x7F` `serviceNotSupportedInActiveSession` | `0x27` is not available in the default session |
| 5 | `read_did(0xF187)` in the extended session, locked | `0x33` `securityAccessDenied` | `0xF187` is declared `read_security_level: 1` |

Before TestLab 1.7.0 the virtual ECU answered step 2 with `0x33`, a rule of
its own; an EDS ECU answers `0x31`, and the virtual ECU now does too.

```yaml
- action: read_did
  did: "0xDEAD"
  expect_nrc: "0x31"
```

## Why the positive control matters

Steps 6–9 repeat the read *correctly*: unlock with SecurityAccess in the
extended session, read `0xF187`, and assert the value is not itself a
negative response.

Without that, a campaign of pure rejections passes just as happily against
an ECU that rejects **everything** — including a bricked one. Asserting the
rejection and the success together is what makes the result meaningful.

```yaml
- action: read_did
  did: "0xF187"
  save_as: part_number

- action: assert
  variable: part_number
  not_nrc: true
```

## Try breaking it

Change step 1's expectation to a different code:

```yaml
expect_nrc: "0x33"     # was 0x31
```

and re-run. The campaign fails immediately, and the report names both the
expectation and what the ECU really said:

```text
  [01/09] read_did(0xDEAD)                   → FAIL  NRC 0x31 (requestOutOfRange)

  ABORTED at step 1 (on_failure: abort)

  Result:  FAIL
```

That check is worth doing on your own campaigns. A negative test you have
never seen fail is a negative test you cannot trust.

> **Misspelled assertion keys are rejected.** Writing `expect_ncr:` instead
> of `expect_nrc:` used to be silently ignored — the step lost its assertion
> and still reported `OK`. Since
> [#4](https://github.com/Xaloqi/xaloqi-testlab-core/issues/4) the campaign
> is refused before it runs:
>
> ```text
> FAIL  Campaign validation errors:
>        t.steps[0] (read_did): unknown key 'expect_ncr'. Did you mean 'expect_nrc'?
>
>   Refusing to run an invalid campaign.
> ```
>
> Deliberately breaking an assertion once, as above, is still worth doing —
> validation catches a key you typo'd, not a code you got wrong.

## Against real hardware

The same campaign runs unmodified against a real ECU with
[TestLab Pro](https://xaloqi.com) — drop `--virtual` and pass your
interface. Expect to adjust the codes: which NRC an ECU returns for an
unknown DID, and whether security is checked before or after the session
precondition, is genuinely implementation-specific.

## See also

- [`../security_access/`](../security_access/) — the seed/key exchange in full
- [`../github_actions/`](../github_actions/) — run this campaign in CI
