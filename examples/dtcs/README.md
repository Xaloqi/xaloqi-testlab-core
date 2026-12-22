# Test DTCs without an ECU

Diagnostic Trouble Codes are read and cleared through UDS service `0x19`
(ReadDTCInformation) and `0x14` (ClearDiagnosticInformation). This example
exercises that workflow end to end against the built-in TestLab virtual
ECU — no hardware, no CAN interface.

## Install

```bash
pip install xaloqi-tester
```

## Run

From the root of this repository:

```bash
testlab-run \
  --config testlab_config.yaml \
  --campaign examples/dtcs/campaign.yaml \
  --job dtcs \
  --virtual
```

```text
  [01/08] read_dtc                           → OK           (0 ms)
  [02/08] assert                             → OK           (0 ms)
  [03/08] read_dtc_fault_counter             → OK           (0 ms)
  [04/08] read_dtc_permanent                 → OK           (0 ms)
  [05/08] session(extended)                  → OK           (0 ms)
  [06/08] clear_dtc                          → OK           (0 ms)
  [07/08] read_dtc                           → OK           (0 ms)
  [08/08] assert                             → OK           (0 ms)

  Result:  PASS
  Steps:   8/8 steps passed
```

## What this is actually testing

**The virtual ECU has no faults set, and it reports the two DTCs its config
declares, each with status `0x50`.** `0x50` is "test not completed since the
last clear" and "test not completed this operation cycle": no fault. An EDS
ECU does the same, because `read_dtc` asks with status mask `0xFF` and `0x50`
matches it. A failed or confirmed DTC would have bit 0 or bit 3 set. This
recipe teaches the *shape* of DTC testing (the request/response workflow and
the assertions around it), not fault injection.

`testlab_config.yaml` declares the two codes:

```yaml
dtcs:
  - code: "0xC00100"
    description: CAN communication loss — sensor bus
  - code: "0xC00200"
    description: Supply voltage out of range
```

Declaring a DTC is not the same as setting one: the clear in step 6 puts
both back to `0x50`, so the read after it reports the same two codes. Before
TestLab 1.7.0 the virtual ECU knew no DTCs and reported none; an EDS ECU never
did that, so the campaign now expects two.

## The three sub-functions are not interchangeable

`read_dtc`, `read_dtc_fault_counter` and `read_dtc_permanent` are three
different sub-functions of service `0x19`. A real ECU can implement one and
reject another, so the campaign exercises them separately rather than
assuming that supporting `0x19` means supporting all of it:

```yaml
- action: read_dtc
- action: read_dtc_fault_counter
- action: read_dtc_permanent
```

If your ECU rejects one, pin that down explicitly rather than deleting the
step — a rejection you have asserted is information, a step you removed is
not:

```yaml
- action: read_dtc_permanent
  expect_nrc: "0x12"     # subFunctionNotSupported
```

See [`../negative_responses/`](../negative_responses/) for that pattern in
full.

## Why the assert step matters

`read_dtc` on its own tells you *something* came back. The `assert` step
pins down that the saved payload is not itself a negative response:

```yaml
- action: read_dtc
  save_as: dtcs_before

- action: assert
  variable: dtcs_before
  not_nrc: true
```

`assert` also supports `length` and `contains`, which are the useful ones
once your ECU actually has stored codes — `contains: "0xC00100"` asserts a
specific DTC is present in the response.

`dtc_count:` asserts the number of stored codes directly:

```yaml
- action: read_dtc
  dtc_count: 0        # wrong: the two declared DTCs are reported
```

```text
  [01/01] read_dtc      → FAIL  Expected 0 DTC(s), ECU reported 2
```

> It did **not** always work. Until
> [#4](https://github.com/Xaloqi/xaloqi-testlab-core/issues/4), `dtc_count`
> was only ever written as an output field and never compared, so
> `dtc_count: 999` passed against an ECU reporting none. It is a real
> assertion now, on both `read_dtc` and `read_dtc_permanent`.

## Try breaking it

Point an `assert` at a variable that was never saved:

```yaml
- action: assert
  variable: not_a_real_variable
  not_nrc: true
```

```text
  [02/08] assert                             → FAIL  Variable 'not_a_real_variable' not set
```

Or give it a length the response cannot have — `assert` reports both the
real and the expected value:

```text
  [05/05] assert                             → FAIL  length 17 != expected 999
```

## Against real hardware

Run the same campaign unmodified against a real ECU with
[TestLab Pro](https://xaloqi.com): drop `--virtual` and pass your
interface. On hardware with stored faults the reads return real codes, and
`clear_dtc` followed by a re-read becomes a genuine round-trip test.

## See also

- [`../negative_responses/`](../negative_responses/) — asserting rejections correctly
- [`../github_actions/`](../github_actions/) — run this campaign in CI

## DTC records and I/O control against an EDS ECU

Two more campaigns run against EDS examples on `native_sim` (SocketCAN), not the
virtual ECU, which never stores snapshot or extended data:

- `records_power_cut.yaml` — EDS `examples/bms_ecu` built with
  `boards/native_sim/native_sim_nvs.conf`. Job `capture` sets DTC 0xD10100 (the
  example's routine 0xBBF0) and reads 0x19 0x03 / 0x04 / 0x06 / 0x16 / 0x1A; the
  ECU is then killed (a power cut) and started again in the same directory; job
  `after_power_cut` reads the same records and clears them. Pass the ECU's
  `diagnostics_config.yaml` with `--config`: record lengths come from it.

  ```bash
  unshare -rn sh -c 'ip link add zcan0 type vcan && ip link set zcan0 up &&
    core/examples/dtcs/run_records_power_cut.sh <eds>/build/zephyr/zephyr.exe \
        <eds>/examples/bms_ecu/diagnostics_config.yaml zcan0'
  ```

- `io_control_s3.yaml` — EDS `examples/robot_joint_controller_ecu`: 0x2F holds
  DID 0xA020 released, the S3 timer runs out, the ECU has handed control back.
  Needs `--no-keepalive` (otherwise the step after the delay fails: the session
  never ended).

  ```bash
  testlab-run --config <eds>/examples/robot_joint_controller_ecu/diagnostics_config.yaml \
      --campaign core/examples/dtcs/io_control_s3.yaml --interface zcan0 --timeout 1.0 \
      --no-keepalive --job io_control_s3
  ```

