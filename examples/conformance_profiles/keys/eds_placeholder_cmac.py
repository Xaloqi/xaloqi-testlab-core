# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Key function for the EDS basic_ecu profile: the first 4 bytes of
AES-128-CMAC(level_key, seed), the derivation in EDS core/uds_security_algo.c.
level_key comes from the profile's key_params (32 hex characters)."""
from Crypto.Cipher import AES
from Crypto.Hash import CMAC


def key(level: int, seed: bytes, *, level_key: str, key_len: int = 4) -> bytes:
    mac = CMAC.new(bytes.fromhex(level_key), ciphermod=AES)
    mac.update(seed)
    return mac.digest()[:key_len]
