# Test periodic data (SID 0x2A) without an ECU

`ReadDataByPeriodicIdentifier` (UDS `0x2A`) makes the ECU push a data identifier on its own, at a slow, medium or
fast rate, as short messages on a CAN ID of their own (`can.periodic_tx_can_id`), not on the response ID. This
example checks what actually arrives: how many messages, how far apart, and what the payload holds. It uses the
configuration of the Xaloqi EDS `robot_joint_controller_ecu` example (`0xF200` = axis 0 position, `0x5E8` = periodic
CAN ID).

## Install

```bash
pip install xaloqi-tester
```

## Run (virtual ECU)

From the root of this repository:

```bash
testlab-run \
  --config examples/periodic/robot_joint_controller_ecu_diagnostics_config.yaml \
  --campaign examples/periodic/campaign.yaml \
  --job periodic \
  --virtual --sim-from-config
```

```text
  [01/09] session(extended)                  → OK
  [02/09] read_periodic                      → OK           (1504 ms)
  [03/09] assert                             → OK
  [04/09] read_periodic                      → OK           (604 ms)
  [05/09] read_periodic                      → OK           (404 ms)
  [06/09] read_periodic                      → OK           (204 ms)
  [07/09] read_periodic                      → OK
  [08/09] session(default)                   → OK
  [09/09] read_periodic                      → OK

  Result:  PASS
```

## What the steps assert

| Step | Checks |
|---|---|
| 2 slow | exactly 2 messages in 1500 ms, median gap 1000 ms ±30 %, 4-byte signed payload within ±90000 (millidegrees) |
| 3 | the saved payloads are 2 × 4 = 8 bytes |
| 4 medium / 5 fast | message count in a range, median gap 100 ms / 10 ms with a tolerance, same payload checks |
| 6 | a tester listening on another CAN ID (`0x5E9`) sees nothing: the messages are on `0x5E8` |
| 7 | an unknown periodic DID (`0x55`) is refused with `0x31` |
| 8-9 | back in the default session `0x2A` is refused with `0x7F` |

Steps 2, 4 and 5 compare the **median** gap, so one late message on a busy host does not fail a step. The counts and
tolerances for the 10 ms rate are wide for the same reason; tighten them on a quiet bench (a native_sim run measured
medians of 100.0 ms and 10.0 ms, single gaps of 9.7-11.2 ms).

**On the virtual ECU the payload range is a weak check:** the simulator sends the DID's configured value, and
`0xF200` has no live source, so every message carries 0. The length, count and interval checks are real on both.

## DTC stored data (job `stored_data`)

The same robot configuration declares one stored-data record (`dtc_stored_data`, record `0x01` of DTC `0xA00101`:
motor temperature `0xA003` and position `0xA000` at the first failure). The `stored_data` job reads it with
`read_dtc_stored_data` (SID `0x19 0x05`):

```bash
testlab-run \
  --config examples/periodic/robot_joint_controller_ecu_diagnostics_config.yaml \
  --campaign examples/periodic/campaign.yaml \
  --job stored_data \
  --virtual --sim-from-config
```

It checks that the declared record answers with nothing stored (`59 05 01`: zero entries, which is a result, not an
error), that `0xFF` (all records) does too, and that a number the ECU does not have, and `0x00`, are refused with
`0x31`. The virtual ECU never stores data, so it always answers the number alone. On the real firmware, once the
joint fault is raised, `record_count: 1` and a `contains` on the saved bytes check the captured DIDs; the record's
DIDs and lengths come from `dids:` in the merged config.

## Run (real firmware)

Build `examples/robot_joint_controller_ecu` from [Xaloqi EDS](https://github.com/Xaloqi/EDS) for `native_sim` with the
SocketCAN variant (see that example's README), bring up a CAN interface named `zcan0`, start `zephyr.exe`, then:

```bash
testlab-run \
  --config examples/periodic/robot_joint_controller_ecu_diagnostics_config.yaml \
  --campaign examples/periodic/campaign.yaml \
  --job periodic --interface zcan0
```

SocketCAN is part of TestLab Pro; a core-only install stops with a message saying so. The simulated joint sweeps
between -90000 and +90000 millidegrees, so the payload range is a real check there.

## Next

- [`../negative_responses/`](../negative_responses/) asserting rejections correctly
- [`../dtcs/`](../dtcs/) reading and clearing DTCs
