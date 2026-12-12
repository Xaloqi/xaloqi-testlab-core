# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
profile.py -- the per-stack profile for the behaviour suite (layer 2).

A profile describes ONE named, pinned server configuration: which sessions
it offers, a DID it serves, a security level and the key function that
answers its seeds, the DTCs it holds, the timing it declares. The behaviour
checks read every stack-specific fact from here and hard-code none, so the
same check runs against any stack. A field a check needs and the profile
leaves out makes that check "not configured", never "fail".

Profiles are YAML. Numbers may be written as YAML ints (``0x7E0``) or as
strings (``"0x7E0"``). Byte strings are space-separated hex (``"22 F1 90"``).
See README.md ("Behaviour suite") for the full format.

The key function is the profile's own Python code, so no stack's security
algorithm is built into this package:

    security:
      key_function: "keys/my_stack.py:key"      # a file, relative to the profile
      key_function: "my_package.keys:key"       # or an importable module

called as ``key(level, seed, **key_params) -> bytes``, where ``level`` is the
requestSeed sub-function (odd) and ``seed`` the seed bytes the server sent.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import yaml

PROFILE_VERSION = 1

KeyFunction = Callable[..., bytes]


class ProfileError(ValueError):
    """The profile file is malformed (not: the profile leaves a field out)."""


def _int(value: Any, where: str) -> int:
    if isinstance(value, bool):
        raise ProfileError(f"{where}: expected a number, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError:
            pass
    raise ProfileError(f"{where}: expected a number (e.g. 0x7E0), got {value!r}")


def _opt_int(d: Mapping[str, Any], key: str, where: str) -> Optional[int]:
    if key not in d or d[key] is None:
        return None
    return _int(d[key], f"{where}.{key}")


def hex_bytes(value: Any, where: str = "value") -> bytes:
    """'22 F1 90' -> b'\\x22\\xf1\\x90'. Raises ProfileError on bad input."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        raise ProfileError(f"{where}: expected hex bytes like \"22 F1 90\", got {value!r}")
    try:
        return bytes(int(tok, 16) for tok in value.split())
    except ValueError as exc:
        raise ProfileError(f"{where}: bad hex bytes {value!r} ({exc})") from exc


def _opt_hex(d: Mapping[str, Any], key: str, where: str) -> Optional[bytes]:
    if key not in d or d[key] is None:
        return None
    return hex_bytes(d[key], f"{where}.{key}")


def _section(d: Mapping[str, Any], key: str) -> Optional[Mapping[str, Any]]:
    v = d.get(key)
    if v is None:
        return None
    if not isinstance(v, Mapping):
        raise ProfileError(f"{key}: expected a mapping, got {type(v).__name__}")
    return v


@dataclass(frozen=True)
class Addressing:
    physical_request_id: int
    response_id: int
    functional_request_id: Optional[int] = None


@dataclass(frozen=True)
class SessionProbe:
    """A request whose answer tells the default session from the profile's
    first non-default session. Each expected answer is a byte prefix."""

    request: bytes
    in_default: bytes
    in_non_default: bytes


@dataclass(frozen=True)
class Sessions:
    default: int = 0x01
    # Non-default sessions the server enters from the default session with
    # 0x10. The first is the one checks use when they need "a non-default
    # session".
    non_default: List[int] = field(default_factory=list)
    probe: Optional[SessionProbe] = None
    s3_ms: Optional[int] = None
    # A service this configuration serves, but not in the default session.
    default_refused_sid: Optional[int] = None
    # False when the configuration does not serve DiagnosticSessionControl
    # (0x10) at all: checks that need it are then "not configured".
    served: bool = True

    @property
    def primary(self) -> Optional[int]:
        return self.non_default[0] if self.non_default else None


@dataclass(frozen=True)
class Timing:
    p2_ms: Optional[int] = None
    p2_star_ms: Optional[int] = None
    # Allowance for the tester and the bus when a measured time is compared
    # with P2 or P2* (the measurement includes both).
    tolerance_ms: int = 20


@dataclass(frozen=True)
class Did:
    id: int
    session: Optional[int] = None  # None: the default session


@dataclass(frozen=True)
class Security:
    level: int                       # requestSeed sub-function (odd)
    session: Optional[int]           # session to request it in; None: default
    key_function: str
    key_params: Dict[str, Any]
    max_attempts: Optional[int] = None
    delay_ms: Optional[int] = None
    base_dir: Optional[Path] = None

    def load_key_function(self) -> KeyFunction:
        return load_key_function(self.key_function, self.base_dir)

    def resolved_params(self) -> Dict[str, Any]:
        """key_params with ${VAR} expanded from the environment and
        ${PROFILE_DIR} set to the profile's directory."""
        env = dict(os.environ)
        if self.base_dir is not None:
            env.setdefault("PROFILE_DIR", str(self.base_dir))
        out: Dict[str, Any] = {}
        for k, v in self.key_params.items():
            if isinstance(v, str):
                for name, val in env.items():
                    v = v.replace("${" + name + "}", val)
            out[k] = v
        return out


@dataclass(frozen=True)
class Dtcs:
    codes: List[int]
    availability_mask: Optional[int] = None
    # DTCs that may legitimately set a status bit again right after a clear
    # (a monitor that runs at once). Excluded from the after-clear check.
    retested_after_clear: List[int] = field(default_factory=list)
    # The session 0x14 is sent in, when the configuration does not serve it
    # in the default session. None: the default session.
    clear_session: Optional[int] = None


@dataclass(frozen=True)
class Reset:
    sub_function: int = 0x01
    # False when the target does not come back by itself after ECUReset (a
    # process that ends, as a native_sim build does, or a sample that never
    # completes the reset): the check can then assert only that no response
    # came.
    returns_after_reset: bool = True
    recovery_ms: int = 1000


@dataclass(frozen=True)
class Pending:
    """A request this configuration answers with responsePending (0x78)
    before its final response."""

    request: bytes
    final_response: bytes            # expected prefix of the final response
    session: Optional[int] = None


@dataclass(frozen=True)
class Absent:
    """Identifiers this configuration does not serve."""

    sid: Optional[int] = None
    did: Optional[int] = None


@dataclass(frozen=True)
class Profile:
    stack: str
    sample: str
    tested: str
    addressing: Addressing
    sessions: Sessions
    timing: Timing
    absent: Absent
    did: Optional[Did] = None
    security: Optional[Security] = None
    dtcs: Optional[Dtcs] = None
    reset: Optional[Reset] = None
    pending: Optional[Pending] = None
    not_applicable: Dict[str, str] = field(default_factory=dict)
    notes: str = ""
    response_timeout_ms: int = 1000
    silence_ms: int = 500
    path: Optional[Path] = None

    @property
    def label(self) -> str:
        return f"{self.stack} {self.sample} @ {self.tested}"


def load_profile(path: os.PathLike) -> Profile:
    p = Path(path)
    with open(p, "r", encoding="utf-8") as fh:
        d = yaml.safe_load(fh)
    return profile_from_dict(d, base_dir=p.resolve().parent, path=p)


def profile_from_dict(
    d: Mapping[str, Any], *, base_dir: Optional[Path] = None, path: Optional[Path] = None,
) -> Profile:
    if not isinstance(d, Mapping):
        raise ProfileError("a profile is a YAML mapping")
    version = d.get("profile_version", PROFILE_VERSION)
    if version != PROFILE_VERSION:
        raise ProfileError(f"profile_version {version!r} is not supported (expected {PROFILE_VERSION})")
    for key in ("stack", "sample", "tested", "addressing"):
        if key not in d:
            raise ProfileError(f"missing required field {key!r}")

    a = _section(d, "addressing") or {}
    addressing = Addressing(
        physical_request_id=_int(a.get("physical_request_id"), "addressing.physical_request_id"),
        response_id=_int(a.get("response_id"), "addressing.response_id"),
        functional_request_id=_opt_int(a, "functional_request_id", "addressing"),
    )

    s = _section(d, "sessions") or {}
    probe = None
    pr = _section(s, "probe") if s else None
    if pr is not None:
        probe = SessionProbe(
            request=hex_bytes(pr.get("request"), "sessions.probe.request"),
            in_default=hex_bytes(pr.get("in_default"), "sessions.probe.in_default"),
            in_non_default=hex_bytes(pr.get("in_non_default"), "sessions.probe.in_non_default"),
        )
    sessions = Sessions(
        default=_opt_int(s, "default", "sessions") or 0x01,
        non_default=[_int(x, "sessions.non_default[]") for x in (s.get("non_default") or [])],
        probe=probe,
        s3_ms=_opt_int(s, "s3_ms", "sessions"),
        default_refused_sid=_opt_int(s, "default_refused_sid", "sessions"),
        served=bool(s.get("served", True)),
    )

    t = _section(d, "timing") or {}
    tol = _opt_int(t, "tolerance_ms", "timing")
    timing = Timing(p2_ms=_opt_int(t, "p2_ms", "timing"), p2_star_ms=_opt_int(t, "p2_star_ms", "timing"),
                    tolerance_ms=20 if tol is None else tol)

    ab = _section(d, "absent") or {}
    absent = Absent(sid=_opt_int(ab, "sid", "absent"), did=_opt_int(ab, "did", "absent"))

    did = None
    dd = _section(d, "did")
    if dd is not None:
        did = Did(id=_int(dd.get("id"), "did.id"), session=_opt_int(dd, "session", "did"))

    security = None
    sd = _section(d, "security")
    if sd is not None:
        level = _int(sd.get("level"), "security.level")
        if level % 2 != 1:
            raise ProfileError(f"security.level: the requestSeed sub-function is odd, got 0x{level:02X}")
        if not isinstance(sd.get("key_function"), str):
            raise ProfileError("security.key_function: expected \"file.py:function\" or \"module:function\"")
        security = Security(
            level=level,
            session=_opt_int(sd, "session", "security"),
            key_function=sd["key_function"],
            key_params=dict(sd.get("key_params") or {}),
            max_attempts=_opt_int(sd, "max_attempts", "security"),
            delay_ms=_opt_int(sd, "delay_ms", "security"),
            base_dir=base_dir,
        )

    dtcs = None
    dt = _section(d, "dtcs")
    if dt is not None:
        dtcs = Dtcs(
            codes=[_int(x, "dtcs.codes[]") for x in (dt.get("codes") or [])],
            availability_mask=_opt_int(dt, "availability_mask", "dtcs"),
            retested_after_clear=[_int(x, "dtcs.retested_after_clear[]")
                                  for x in (dt.get("retested_after_clear") or [])],
            clear_session=_opt_int(dt, "clear_session", "dtcs"),
        )

    reset = None
    rd = _section(d, "reset")
    if rd is not None:
        reset = Reset(
            sub_function=_opt_int(rd, "sub_function", "reset") or 0x01,
            returns_after_reset=bool(rd.get("returns_after_reset", True)),
            recovery_ms=_opt_int(rd, "recovery_ms", "reset") or 1000,
        )

    pending = None
    pd = _section(d, "pending")
    if pd is not None:
        pending = Pending(
            request=hex_bytes(pd.get("request"), "pending.request"),
            final_response=hex_bytes(pd.get("final_response"), "pending.final_response"),
            session=_opt_int(pd, "session", "pending"),
        )

    na = d.get("not_applicable") or {}
    if not isinstance(na, Mapping):
        raise ProfileError("not_applicable: expected a mapping {check id: reason}")

    return Profile(
        stack=str(d["stack"]),
        sample=str(d["sample"]),
        tested=str(d["tested"]),
        addressing=addressing,
        sessions=sessions,
        timing=timing,
        absent=absent,
        did=did,
        security=security,
        dtcs=dtcs,
        reset=reset,
        pending=pending,
        not_applicable={str(k): str(v) for k, v in na.items()},
        notes=str(d.get("notes", "")),
        response_timeout_ms=_opt_int(d, "response_timeout_ms", "profile") or 1000,
        silence_ms=_opt_int(d, "silence_ms", "profile") or 500,
        path=path,
    )


def load_key_function(spec: str, base_dir: Optional[Path] = None) -> KeyFunction:
    """Resolve ``"file.py:function"`` (relative to base_dir) or
    ``"package.module:function"`` to a callable."""
    if ":" not in spec:
        raise ProfileError(f"key_function {spec!r}: expected \"file.py:function\" or \"module:function\"")
    target, func_name = spec.rsplit(":", 1)
    if target.endswith(".py"):
        file = Path(target)
        if not file.is_absolute() and base_dir is not None:
            file = base_dir / file
        if not file.is_file():
            raise ProfileError(f"key_function {spec!r}: no file {file}")
        mod_name = f"_xaloqi_profile_key_{abs(hash(str(file.resolve())))}"
        spec_obj = importlib.util.spec_from_file_location(mod_name, file)
        if spec_obj is None or spec_obj.loader is None:
            raise ProfileError(f"key_function {spec!r}: cannot load {file}")
        module = importlib.util.module_from_spec(spec_obj)
        spec_obj.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    fn = getattr(module, func_name, None)
    if not callable(fn):
        raise ProfileError(f"key_function {spec!r}: {func_name!r} is not a function in {target}")
    return fn
