# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
_auth.py — the tester side of UDS SID 0x29 Authentication, APCE
unidirectional (PKI certificate exchange, ECDSA P-256).

What the ECU (EDS v1) expects, and what this module produces:

  29 01 00 Lcert <certificate DER> Lch [challengeClient]
        -> 69 01 11 Lch <challengeServer> Lepk(0000)
  29 03 Lpown <proof> 0000
        -> 69 03 12 0000

The proof is a raw ECDSA-P256 signature r || s (64 bytes) over
SHA-256(challengeServer || challengeClient), challengeClient only if the
tester sent one. Signing uses pycryptodome, already a dependency of
xaloqi-tester (deterministic nonces, RFC 6979).
"""

from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Union

_PEM_RE = re.compile(
    r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", re.S)


def load_certificate(source: Union[str, Path, bytes]) -> bytes:
    """A certificate as DER, from a PEM or DER file path, or bytes of either."""
    data = Path(source).read_bytes() if isinstance(source, (str, Path)) else bytes(source)
    if data.lstrip().startswith(b"-----BEGIN"):
        m = _PEM_RE.search(data.decode("ascii", errors="replace"))
        if m is None or m.group(1) != "CERTIFICATE":
            raise ValueError("no CERTIFICATE block in the PEM")
        return base64.b64decode("".join(m.group(2).split()))
    if not data or data[0] != 0x30:
        raise ValueError("not a DER certificate (no outer SEQUENCE)")
    return data


def load_private_key(source: Union[str, Path, bytes]):
    """A P-256 private key (PEM or DER) as a pycryptodome ECC key."""
    from Crypto.PublicKey import ECC
    data = Path(source).read_bytes() if isinstance(source, (str, Path)) else bytes(source)
    key = ECC.import_key(data)
    if not key.has_private():
        raise ValueError("the key file holds no private key")
    if key.curve not in ("NIST P-256", "p256", "P-256", "prime256v1", "secp256r1"):
        raise ValueError(f"the 0x29 profile signs with P-256, not {key.curve}")
    return key


def sign_challenge(key, challenge_server: bytes, challenge_client: bytes = b"") -> bytes:
    """Proof of ownership: ECDSA-P256/SHA-256 over server || client, raw r || s."""
    from Crypto.Hash import SHA256
    from Crypto.Signature import DSS
    h = SHA256.new(bytes(challenge_server) + bytes(challenge_client))
    return DSS.new(key, "deterministic-rfc6979", encoding="binary").sign(h)


def certificate_has_role(cert_der: bytes, role: str) -> bool:
    """True if the certificate carries `role` as a DER UTF8String.

    A sanity check that a campaign pairs the role it names with the
    certificate it sends; the ECU decides what the role is worth.
    """
    raw = role.encode("utf-8")
    if not 0 < len(raw) < 128:
        return False
    return (bytes([0x0C, len(raw)]) + raw) in cert_der
