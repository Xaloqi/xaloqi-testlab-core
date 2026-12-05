# Test UDS Authentication (SID 0x29) against an EDS ECU

This campaign checks SID 0x29 Authentication, APCE unidirectional (PKI certificate exchange, ECDSA P-256), on a
real ECU: a Xaloqi EDS build with `CONFIG_EDS_AUTH` (`examples/basic_ecu_doip` or `examples/dual_transport_ecu`
built with `auth.conf`). The built-in virtual ECU does not implement 0x29 and answers `7F 29 11`, so this example
does not run with `--virtual`.

## What it checks

| Job | Checks |
|---|---|
| `auth_unlocks_write` | DID 0xF187 is refused with 0x34 (authenticationRequired) before, writable after a valid proof, still writable after a return to the default session, refused again after deAuthenticate |
| `auth_role_not_granted` | a valid certificate whose role does not grant the level: 0x33 |
| `auth_refusals` | wrong root (0x52), proof with the wrong key (0x58), a replayed proof (0x24), a proof for a stale challenge (0x58), no role (0x55) |
| `auth_lockout` | three refused proofs: 0x36, then 0x37 during the delay, then a valid authentication after it |

## The `authenticate` action

```yaml
- action: authenticate
  cert: examples/authentication/pki/tester_calibration.pem   # PEM or DER
  key:  examples/authentication/pki/tester_key.pem           # P-256 private key
  role: calibration           # optional: the certificate must carry it
  client_challenge: "0102"    # optional, hex: signed after the server challenge
  mode: normal                # normal | replay | stale_challenge
  expect_nrc: "0x58"          # optional, as for every action
- action: deauthenticate
```

The proof is a raw ECDSA-P256 signature (r || s) over SHA-256(challengeServer || challengeClient).

## The test PKI

The campaign reads its certificates and keys from `pki/` next to it. They are **TEST-ONLY and public**: never use
them on a product. This directory is not part of the `xaloqi-testlab-core` repository or the PyPI package. Copy the
files from the public EDS repository, `examples/common/auth/pki/`, into `examples/authentication/pki/`. EDS's
examples built with `auth.conf` trust the matching root, `examples/common/auth/test_root_cert.pem`. The ECU maps role `calibration` to the 0x27 level 0x01 and `viewer` to
0x03.

## Run

From `core/`, with xaloqi-tester-pro for the CAN or DoIP transport, against an ECU built as above:

```bash
testlab-run --config testlab_config.yaml --campaign examples/authentication/campaign.yaml --all --interface <can>
```
