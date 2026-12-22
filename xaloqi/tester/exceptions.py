# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
exceptions.py — Exception hierarchy for xaloqi-tester.
"""


class UdsError(Exception):
    """Base class for all xaloqi-tester errors."""


class NrcError(UdsError):
    """ECU returned a Negative Response Code."""

    def __init__(self, sid: int, nrc: int, name: str) -> None:
        self.sid = sid
        self.nrc = nrc
        self.name = name
        super().__init__(str(self))

    def __str__(self) -> str:
        return (
            f"NRC 0x{self.nrc:02X} ({self.name}) for SID 0x{self.sid:02X}"
        )


class TimeoutError(UdsError):
    """No response received within the configured timeout."""

    def __init__(self, sid: int, timeout: float) -> None:
        self.sid = sid
        self.timeout = timeout
        super().__init__(
            f"Timeout waiting for response to SID 0x{sid:02X} "
            f"(timeout={timeout:.3f}s)"
        )


class ResponsePendingTimeoutError(TimeoutError):
    """The ECU kept answering NRC 0x78 (responsePending) past the tester's cap.

    A subclass of :class:`TimeoutError`, so code that already treats a
    timeout as "no final response" keeps doing so.
    """

    def __init__(self, sid: int, pending_count: int, elapsed: float, cap: float) -> None:
        self.pending_count = pending_count
        self.elapsed = elapsed
        self.cap = cap
        super().__init__(sid=sid, timeout=cap)
        self.args = (
            f"No final response to SID 0x{sid:02X} after {pending_count} "
            f"responsePending (0x78) frames in {elapsed:.3f}s "
            f"(max_pending={cap:.3f}s)",
        )

    def __str__(self) -> str:
        return self.args[0]


class TransportError(UdsError):
    """ISO-TP framing or CAN bus error."""


class RoutingActivationRefused(TransportError):
    """DoIP routing activation answered with a refusal (ISO 13400-2).

    ``code`` is the routing activation response code. 0x01 means the entity
    has no free socket for another tester: an ECU that checked the current
    tester with an alive check and found it alive refuses a newcomer this
    way (EDS#409). A subclass of :class:`TransportError`, so code that
    catches that keeps working.
    """

    NAMES = {
        0x00: "unknown source address",
        0x01: "all sockets registered and active",
        0x02: "source address differs from the one registered on this socket",
        0x03: "source address already registered and active on another socket",
        0x04: "missing authentication",
        0x05: "rejected confirmation",
        0x06: "unsupported routing activation type",
        0x11: "confirmation required, routing not active",
    }

    def __init__(self, code: int) -> None:
        self.code = code
        name = self.NAMES.get(code, "refused")
        super().__init__(f"DoIP: Routing Activation failed with code 0x{code:02X} ({name})")


class FlowControlOverflowError(TransportError):
    """ECU rejected the multi-frame transfer with Flow Control OVERFLOW (FS=2)."""


class SovdError(UdsError):
    """OpenSOVD REST API returned an error status code."""

    def __init__(self, status_code: int, path: str, detail: object = None) -> None:
        self.status_code = status_code
        self.path = path
        self.detail = detail
        super().__init__(
            f"SOVD {status_code} on {path}"
            + (f": {detail}" if detail else "")
        )


class ConfigError(UdsError):
    """Invalid or missing configuration."""


class LicenseError(UdsError):
    """License key missing, invalid, or expired."""
