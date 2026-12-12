# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""
test_conformance_behaviour.py -- the behaviour suite (layer 2) and its
profile format.

1. Every check passes against examples/conformance_bindings/
   reference_behaviour_stub.py, a server that behaves as the checks expect.
2. Every check FAILS against the stub with the one deviation it exists to
   catch (the "a check isn't done until it has failed" rule), and the
   failure names the step.
3. Missing profile fields give "not configured", never "fail"; a profile's
   not_applicable entry gives "not applicable".
4. Security-relevant results are withheld from non-private output.
5. The shipped stack profiles load.
"""
import copy
import subprocess
import sys
from pathlib import Path

import pytest

_CORE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_CORE / "examples" / "conformance_bindings"))

from xaloqi.tester.conformance.behaviour import (  # noqa: E402
    CHECKS, FAIL, NOT_APPLICABLE, NOT_CONFIGURED, PASS, WITHHELD,
    BehaviourReport, CheckResult, UdsTesterLink, format_report, report_as_dict,
    run_behaviour_suite,
)
from xaloqi.tester.conformance.profile import (  # noqa: E402
    ProfileError, load_key_function, load_profile, profile_from_dict,
)

from reference_behaviour_stub import (  # noqa: E402
    DEVIATIONS, PROFILE, ReferenceBehaviourBus, ReferenceBehaviourServer,
)

_PROFILES_DIR = _CORE / "examples" / "conformance_profiles"


async def _run(deviations=(), profile_dict=None, check_ids=None):
    profile = profile_from_dict(profile_dict or PROFILE)
    bus = ReferenceBehaviourBus(ReferenceBehaviourServer(deviations))
    async with UdsTesterLink(bus, profile) as link:
        return await run_behaviour_suite(link, profile, check_ids=check_ids,
                                         command=lambda cid: f"repro {cid}")


def _by_id(report):
    return {r.check_id: r for r in report.results}


# ---------------------------------------------------------------------------
# 1. A server that behaves passes everything
# ---------------------------------------------------------------------------


async def test_every_check_passes_against_the_reference_stub():
    report = await _run()
    bad = [(r.check_id, r.outcome, r.detail) for r in report.results if r.outcome != PASS]
    assert not bad, bad
    assert len(report.results) == len(CHECKS)


def test_every_check_cites_a_clause_and_summarises_it():
    ids = [c.id for c in CHECKS]
    assert len(ids) == len(set(ids))
    for c in CHECKS:
        assert c.clause.startswith("ISO "), c.id
        assert len(c.summary) > 40, c.id


# ---------------------------------------------------------------------------
# 2. Each check fails on the deviation it exists to catch
# ---------------------------------------------------------------------------

CAUGHT_BY = [
    ("BEH-SES-01", "dsc_short_response", "expected 6"),
    ("BEH-SES-01", "dsc_no_session_change", "session probe shows the default session"),
    ("BEH-SES-02", "s3_never_expires", "after S3 + 500 ms"),
    ("BEH-SES-02", "s3_too_short", "after 0.9 x S3"),
    ("BEH-SES-03", "tp_does_not_restart_s3", "with TesterPresent"),
    ("BEH-NRC-01", "length_before_sid", "SID with five extra bytes"),
    ("BEH-NRC-02", "length_before_session", "expected 7F 85 7F, got 7F 85 13"),
    ("BEH-NRC-03", "subfn_after_length", "one byte too many"),
    ("BEH-NRC-03", "no_min_length", "no sub-function byte"),
    ("BEH-NRC-03", "dsc_extra_bytes_accepted", "10 01 (supported) with one byte too many"),
    ("BEH-SPR-01", "spr_ignored", "expected no response"),
    ("BEH-SPR-01", "spr_suppresses_nrc", "the NRC is not suppressed"),
    ("BEH-SPR-02", "reset_ignores_spr", "reset, suppressed"),
    ("BEH-FUN-01", "functional_nrcs_sent", "expected no response"),
    ("BEH-FUN-01", "functional_ignored", "the server answers functional requests"),
    ("BEH-TP-01", "tp_any_subfunction", "3E 01"),
    ("BEH-SEC-01", "unlocked_seed_nonzero", "expected all zeros"),
    ("BEH-SEC-02", "key_without_seed_is_0x35", "expected 7F 27 24, got 7F 27 35"),
    ("BEH-SEC-03", "any_key_accepted", "expected 7F 27 35, got 67 02"),
    ("BEH-SEC-04", "no_lockout", "wrong key 3/3: sent"),
    ("BEH-SEC-04", "delay_answers_0x36", "expected 7F 27 37, got 7F 27 36"),
    ("BEH-SEC-05", "no_relock_on_session_change", "still unlocked"),
    ("BEH-PND-01", "pending_first_late", "the first 0x78 came"),
    ("BEH-PND-01", "pending_gap_too_long", "more than P2*server"),
    ("BEH-TIM-01", "dsc_wrong_timing", "(P2 100 ms, P2* 300 ms), expected"),
    ("BEH-DTC-01", "count_mismatch", "19 01 counts"),
    ("BEH-DTC-02", "mask_ignored", "which does not have that bit"),
    ("BEH-DTC-03", "clear_keeps_status", "after the clear"),
]


@pytest.mark.parametrize("check_id,deviation,needle", CAUGHT_BY)
async def test_check_fails_on_its_deviation(check_id, deviation, needle):
    report = await _run([deviation], check_ids=[check_id])
    r = report.results[0]
    assert r.outcome == FAIL, (r.outcome, r.detail)
    assert needle in r.detail, r.detail
    assert r.command == f"repro {check_id}"
    assert r.transcript, "a failure carries its transcript"


def test_every_check_and_every_deviation_is_covered():
    assert {c.id for c in CHECKS} == {cid for cid, _, _ in CAUGHT_BY}
    assert DEVIATIONS == {d for _, d, _ in CAUGHT_BY}


# ---------------------------------------------------------------------------
# 3. Not configured / not applicable
# ---------------------------------------------------------------------------


async def test_a_minimal_profile_gives_not_configured_never_fail():
    minimal = {k: copy.deepcopy(PROFILE[k]) for k in ("stack", "sample", "tested")}
    minimal["addressing"] = {"physical_request_id": 0x7E0, "response_id": 0x7E8}
    minimal["silence_ms"] = 150
    report = await _run(profile_dict=minimal)
    outcomes = {r.check_id: r.outcome for r in report.results}
    # Checks that need nothing beyond ISO-defined requests still run.
    assert outcomes["BEH-NRC-03"] == PASS
    assert outcomes["BEH-TP-01"] == PASS
    assert outcomes["BEH-SPR-01"] == PASS
    for cid in ("BEH-SES-01", "BEH-SES-02", "BEH-SES-03", "BEH-NRC-01", "BEH-NRC-02",
                "BEH-SPR-02", "BEH-FUN-01", "BEH-SEC-01", "BEH-SEC-02", "BEH-SEC-03",
                "BEH-SEC-04", "BEH-SEC-05", "BEH-PND-01", "BEH-TIM-01", "BEH-DTC-01",
                "BEH-DTC-02", "BEH-DTC-03"):
        assert outcomes[cid] == NOT_CONFIGURED, (cid, outcomes[cid])
    assert FAIL not in outcomes.values()
    assert "does not declare" in _by_id(report)["BEH-FUN-01"].detail


async def test_a_configuration_without_0x10_skips_what_needs_it():
    """sessions.served: false (a sample that answers 0x11 to every 0x10)."""
    p = copy.deepcopy(PROFILE)
    p["sessions"] = {"served": False}
    for k in ("security", "pending", "timing"):
        p.pop(k)
    report = await _run(profile_dict=p)
    outcomes = {r.check_id: r.outcome for r in report.results}
    for cid in ("BEH-SES-01", "BEH-SES-02", "BEH-SES-03", "BEH-NRC-03", "BEH-SPR-01"):
        assert outcomes[cid] == NOT_CONFIGURED, (cid, outcomes[cid])
        assert "0x10" in _by_id(report)[cid].detail
    for cid in ("BEH-TP-01", "BEH-NRC-01", "BEH-FUN-01", "BEH-SPR-02", "BEH-DTC-01", "BEH-DTC-02"):
        assert outcomes[cid] == PASS, (cid, _by_id(report)[cid].detail)
    assert "0x12" not in _by_id(report)["BEH-FUN-01"].detail
    assert not any("10 01" in t for r in report.results for t in r.transcript)


async def test_not_applicable_comes_from_the_profile_with_its_reason():
    p = copy.deepcopy(PROFILE)
    p["not_applicable"] = {"BEH-TP-01": "a reason given by the profile"}
    report = await _run(["tp_any_subfunction"], profile_dict=p, check_ids=["BEH-TP-01"])
    r = report.results[0]
    assert r.outcome == NOT_APPLICABLE
    assert r.detail == "a reason given by the profile"


async def test_a_target_that_does_not_come_back_is_judged_on_silence_only():
    p = copy.deepcopy(PROFILE)
    p["reset"] = {"sub_function": 0x01, "returns_after_reset": False}
    report = await _run(profile_dict=p, check_ids=["BEH-SPR-02"])
    r = report.results[0]
    assert r.outcome == PASS and "not observed" in r.detail
    report = await _run(["reset_ignores_spr"], profile_dict=p, check_ids=["BEH-SPR-02"])
    assert report.results[0].outcome == FAIL


async def test_a_broken_security_precondition_is_named_as_one():
    """A level the session change did not lock: SEC-02 cannot reach the
    behaviour it tests and must say so, not report a wrong NRC."""
    report = await _run(["no_relock_on_session_change"], check_ids=["BEH-SEC-01", "BEH-SEC-02"])
    r = _by_id(report)["BEH-SEC-02"]
    assert r.outcome == FAIL
    assert r.detail.startswith("precondition not met") and "fresh target" in r.detail


async def test_destructive_checks_run_last():
    report = await _run()
    ids = [r.check_id for r in report.results]
    assert ids[-1] == "BEH-SPR-02"


# ---------------------------------------------------------------------------
# 4. Security-relevant results are withheld unless private
# ---------------------------------------------------------------------------


def _report_with_security_fail():
    rep = BehaviourReport(profile_label="x")
    rep.results.append(CheckResult("BEH-X-01", "a security check", "ISO", FAIL,
                                   "SECRET-DETAIL", security_relevant=True,
                                   command="repro-secret", transcript=["SECRET-TRANSCRIPT"]))
    rep.results.append(CheckResult("BEH-X-02", "an ordinary check", "ISO", PASS, "OK"))
    return rep


def test_security_relevant_fail_is_withheld_from_public_output():
    rep = _report_with_security_fail()
    text = format_report(rep, private=False, verbose=True)
    assert "SECRET" not in text and "repro-secret" not in text
    assert "[WITHHELD] BEH-X-01" in text
    assert "0 fail" in text and "1 withheld" in text
    assert rep.failed(private=False) == 0
    d = report_as_dict(rep, private=False)
    assert d["results"][0] == {"check": "BEH-X-01", "title": "a security check",
                               "clause": "ISO", "outcome": WITHHELD}


def test_security_relevant_fail_is_shown_when_private():
    rep = _report_with_security_fail()
    text = format_report(rep, private=True)
    assert "[FAIL] BEH-X-01" in text and "SECRET-DETAIL" in text
    assert rep.failed(private=True) == 1


# ---------------------------------------------------------------------------
# 5. Profile format
# ---------------------------------------------------------------------------


def test_profile_parses_hex_strings_and_ints():
    p = copy.deepcopy(PROFILE)
    p["addressing"]["physical_request_id"] = "0x7E0"
    prof = profile_from_dict(p)
    assert prof.addressing.physical_request_id == 0x7E0
    assert prof.sessions.probe.request == bytes([0x22, 0xF1, 0x87])
    assert prof.sessions.primary == 0x03


@pytest.mark.parametrize("mutate,needle", [
    (lambda p: p.pop("addressing"), "addressing"),
    (lambda p: p.update(profile_version=99), "profile_version"),
    (lambda p: p.update(security={"level": 2, "key_function": "x.py:k"}), "odd"),
    (lambda p: p["sessions"]["probe"].update(request="ZZ"), "bad hex"),
])
def test_profile_errors_are_named(mutate, needle):
    p = copy.deepcopy(PROFILE)
    mutate(p)
    with pytest.raises(ProfileError, match=needle):
        profile_from_dict(p)


def test_key_function_loads_from_a_file_next_to_the_profile(tmp_path):
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "k.py").write_text("def key(level, seed, **kw):\n    return bytes(b ^ kw['x'] for b in seed)\n")
    prof_file = tmp_path / "p.yaml"
    prof_file.write_text(
        "stack: s\nsample: x\ntested: t\n"
        "addressing: {physical_request_id: 0x7E0, response_id: 0x7E8}\n"
        "security: {level: 0x01, key_function: 'keys/k.py:key', key_params: {x: 0xFF}}\n")
    prof = load_profile(prof_file)
    fn = prof.security.load_key_function()
    assert fn(1, b"\x00\x0F", **prof.security.resolved_params()) == b"\xFF\xF0"
    with pytest.raises(ProfileError, match="no file"):
        load_key_function("missing.py:key", tmp_path)


@pytest.mark.skipif(not _PROFILES_DIR.is_dir(), reason="stack profiles are not in this tree")
# A profile the public export leaves out (scripts/export_core.sh) is skipped, not failed.
@pytest.mark.parametrize("name", [
    pytest.param(n, marks=pytest.mark.skipif(
        not (_PROFILES_DIR / n).is_file(), reason=f"{n} is not in this tree"))
    for n in ("eds_basic_ecu.yaml", "iso14229_linux_rdbi_wdbi.yaml",
              "iso14229_linux_security_access.yaml")])
def test_shipped_stack_profiles_load(name):
    prof = load_profile(_PROFILES_DIR / name)
    assert prof.stack and prof.tested
    for cid in prof.not_applicable:
        assert cid in {c.id for c in CHECKS}, cid


def test_cli_lists_the_checks():
    out = subprocess.run([sys.executable, "-m", "xaloqi.tester.conformance", "behaviour", "--list"],
                         capture_output=True, text=True, check=True).stdout
    for c in CHECKS:
        assert c.id in out
