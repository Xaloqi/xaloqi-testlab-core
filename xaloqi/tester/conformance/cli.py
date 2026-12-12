# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
cli.py -- `python3 -m xaloqi.tester.conformance` entry point.

    python3 -m xaloqi.tester.conformance --suite isotp --interface vcan0 --can-id 0x7E0
    python3 -m xaloqi.tester.conformance --suite uds-sid --interface vcan0 --rx-id 0x7E8 --tx-id 0x7E0
    python3 -m xaloqi.tester.conformance --suite doip --host 192.0.2.10 --port 13400
    python3 -m xaloqi.tester.conformance behaviour --profile my_stack.yaml --interface vcan0

This is deliberately thin: it wires one of this module's own run_*_suite
functions to a transport you point it at. The CAN suites use the python-can
binding shipped in this package (python_can_bus.py; install the extra with
`pip install "xaloqi-tester[can]"`). To use your own transport instead, put a
module named can_frame_python_can.py defining PythonCanBus in a directory and
pass it with --bindings-dir.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import shlex
import sys

from .runner import DoipRawProbe, run_doip_suite, run_isotp_suite, run_uds_sid_suite
from .vectors import load_suite


def _print_report(report) -> None:
    for r in report.results:
        if r.skipped:
            status = "SKIP"
        elif r.passed:
            status = "PASS"
        else:
            status = "FAIL"
        print(f"  [{status}] {r.vector_id} ({r.vector_name})")
        if r.upstream_citation:
            print(f"         source: {r.upstream_citation}")
        if status != "PASS":
            print(f"         {r.detail}")
    print(report.summary())


def _can_bus_class(bindings_dir):
    """PythonCanBus from --bindings-dir if given, else the packaged one."""
    if bindings_dir:
        sys.path.insert(0, str(bindings_dir))
        return importlib.import_module("can_frame_python_can").PythonCanBus
    try:
        from .python_can_bus import PythonCanBus
    except ImportError as exc:
        raise SystemExit(
            f"python-can is not installed ({exc}). Install the extra:\n"
            '    pip install "xaloqi-tester[can]"\n'
            "or pass --bindings-dir with your own can_frame_python_can.py."
        ) from exc
    return PythonCanBus


async def _run_isotp(args: argparse.Namespace) -> int:
    bus = _can_bus_class(args.bindings_dir)(channel=args.interface)
    suite = load_suite("isotp")
    report = await run_isotp_suite(
        bus, suite, default_can_id=int(args.can_id, 16),
        include_can_fd=args.include_can_fd,
        include_fixture_dependent=args.include_fixture_dependent,
    )
    await bus.close()
    _print_report(report)
    return 0 if report.all_passed else 1


async def _run_uds_sid(args: argparse.Namespace) -> int:
    from xaloqi.tester import UdsTester

    bus_class = _can_bus_class(args.bindings_dir)

    # A bare interface STRING here would have UdsTester look up "socketcan"
    # in xaloqi-tester-pro's transport registry -- the exact dependency
    # this corpus must not have (see this package's README). Passing an
    # already-constructed CanBus OBJECT instead takes the one path
    # UdsTester never license-gates: see xaloqi.tester.UdsTester.__aenter__,
    # the `else: self._bus = self._interface` branch.
    bus = bus_class(channel=args.interface)
    suite = load_suite("uds_sid")
    async with UdsTester(
        interface=bus, rx_id=int(args.rx_id, 16), tx_id=int(args.tx_id, 16),
        keepalive=False,
    ) as tester:
        report = await run_uds_sid_suite(
            tester.raw_exchange, suite, include_fixture_dependent=args.include_fixture_dependent,
        )
    _print_report(report)
    return 0 if report.all_passed else 1


async def _run_doip(args: argparse.Namespace) -> int:
    probe = DoipRawProbe(args.host, args.port)
    await probe.open()
    try:
        suite = load_suite("doip")
        report = await run_doip_suite(
            probe, suite, include_fixture_dependent=args.include_fixture_dependent,
        )
    finally:
        await probe.close()
    _print_report(report)
    return 0 if report.all_passed else 1


def _behaviour_command(args: argparse.Namespace, check_id: str) -> str:
    from .behaviour import check_by_id

    parts = ["python3", "-m", "xaloqi.tester.conformance", "behaviour",
             "--profile", args.profile, "--interface", args.interface, "--check", check_id]
    if args.bindings_dir:
        parts += ["--bindings-dir", str(args.bindings_dir)]
    if check_by_id(check_id).security_relevant:
        parts.append("--private")
    return " ".join(shlex.quote(p) for p in parts)


async def _run_behaviour(args: argparse.Namespace) -> int:
    from .behaviour import UdsTesterLink, format_report, report_as_dict, run_behaviour_suite
    from .profile import load_profile

    profile = load_profile(args.profile)
    bus = _can_bus_class(args.bindings_dir)(channel=args.interface)
    try:
        async with UdsTesterLink(bus, profile) as link:
            report = await run_behaviour_suite(
                link, profile, check_ids=args.check or None,
                command=lambda cid: _behaviour_command(args, cid),
            )
    finally:
        await bus.close()
    print(format_report(report, private=args.private, verbose=args.verbose))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report_as_dict(report, private=args.private), fh, indent=2)
    return 0 if report.failed(private=args.private) == 0 else 1


def _list_behaviour_checks() -> int:
    from .behaviour import CHECKS

    for c in CHECKS:
        flags = [f for f, on in (("security-relevant", c.security_relevant),
                                 ("destructive: runs last", c.destructive)) if on]
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        print(f"{c.id}  {c.title}{suffix}\n    {c.clause}\n    {c.summary}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m xaloqi.tester.conformance",
        description="UDS transport/service conformance vectors -- byte-exact, independently sourced.",
    )
    sub = parser.add_subparsers(dest="suite", required=True)

    p_isotp = sub.add_parser("isotp", help="ISO 15765-2 raw CAN frame vectors")
    p_isotp.add_argument("--interface", required=True, help="SocketCAN interface, e.g. vcan0")
    p_isotp.add_argument("--can-id", default="0x7E0", help="arbitration ID to send requests on")
    p_isotp.add_argument("--include-can-fd", action="store_true")
    p_isotp.add_argument("--include-fixture-dependent", action="store_true",
                          help="also run vectors that need a non-default block_size/stmin "
                               "the target almost certainly isn't configured with")
    p_isotp.add_argument("--bindings-dir", default=None,
                          help="directory holding your own can_frame_python_can.py (PythonCanBus); "
                               "default: the python-can binding shipped in this package")

    p_uds = sub.add_parser("uds-sid", help="ISO 14229-1 complete-PDU vectors")
    p_uds.add_argument("--interface", required=True, help="SocketCAN interface, e.g. vcan0")
    p_uds.add_argument("--rx-id", default="0x7E8", help="ECU's response CAN ID")
    p_uds.add_argument("--tx-id", default="0x7E0", help="ECU's request CAN ID")
    p_uds.add_argument("--include-fixture-dependent", action="store_true",
                        help="also run vectors needing DID 0x0001 / RID 0x0012 / the XOR "
                             "security stub -- see corpus/uds_sid.json's fixture_note per vector")
    p_uds.add_argument("--bindings-dir", default=None,
                        help="directory holding your own can_frame_python_can.py (PythonCanBus); "
                             "default: the python-can binding shipped in this package")

    p_doip = sub.add_parser("doip", help="ISO 13400-2 raw TCP byte vectors")
    p_doip.add_argument("--host", required=True)
    p_doip.add_argument("--port", type=int, default=13400)
    p_doip.add_argument("--include-fixture-dependent", action="store_true",
                         help="also run vectors that assume entity address 0x0001/0x1234 "
                              "and tester address 0x0E00 -- see corpus/doip.json's fixture_note")

    p_beh = sub.add_parser(
        "behaviour",
        help="ISO 14229-1 behaviour checks driven by a per-stack profile (layer 2)",
        description="Behaviour checks (sessions, S3, NRC order, suppressPosRsp, functional "
                    "addressing, ...) against one server, with every stack-specific fact read "
                    "from --profile. Security-relevant results are withheld unless --private.",
    )
    p_beh.add_argument("--profile", help="the stack's profile (YAML)")
    p_beh.add_argument("--interface", help="SocketCAN interface, e.g. vcan0")
    p_beh.add_argument("--check", action="append", metavar="ID",
                       help="run only this check (repeatable); default: all")
    p_beh.add_argument("--list", action="store_true", help="list the checks and exit")
    p_beh.add_argument("--private", action="store_true",
                       help="show security-relevant results; keep this output out of public logs")
    p_beh.add_argument("--verbose", action="store_true", help="print every transcript")
    p_beh.add_argument("--json", metavar="PATH", help="also write the report as JSON")
    p_beh.add_argument("--bindings-dir", default=None,
                       help="directory holding your own can_frame_python_can.py (PythonCanBus); "
                            "default: the python-can binding shipped in this package")

    args = parser.parse_args()

    if args.suite == "isotp":
        return asyncio.run(_run_isotp(args))
    if args.suite == "uds-sid":
        return asyncio.run(_run_uds_sid(args))
    if args.suite == "doip":
        return asyncio.run(_run_doip(args))
    if args.suite == "behaviour":
        if args.list:
            return _list_behaviour_checks()
        if not args.profile or not args.interface:
            parser.error("behaviour: --profile and --interface are required (or --list)")
        return asyncio.run(_run_behaviour(args))
    parser.error(f"unknown suite {args.suite!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
