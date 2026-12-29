# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""Every campaign shipped in the repo passes on --virtual, as testlab-run runs it.

The simulator now refuses what an EDS ECU refuses (TestLab#93, #94, #96), so a
shipped campaign that only passed because the simulator was lax fails here
instead of in a customer's first run. Two of them did: dtcs (ClearDiagnostic
in the default session) and firmware_download (a second RequestDownload).
Since 1.7.0 the bundled config's `dids:` are the simulator's model, as
testlab-run builds it by default (#95); negative_responses failed that way.
"""
import asyncio
import os
from pathlib import Path

import pytest
import yaml

import xaloqi.examples

_CORE = Path(__file__).resolve().parent.parent
# The bundled config and campaigns come from the installed package, so the
# test also runs where CI copies tests/ + examples/ into a scratch dir to test
# the installed package (TestLab#113).
_PKG_EXAMPLES = Path(xaloqi.examples.__file__).parent
_CONFIG = _PKG_EXAMPLES / "testlab_config.yaml"
_CAMPAIGNS = sorted([*(_CORE / "campaigns").glob("*.yaml"),
                     *(_CORE / "examples").glob("*/campaign.yaml"),
                     *(_PKG_EXAMPLES / "campaigns").glob("*.yaml")])
# xaloqi.sim does not implement SID 0x29 (EDS#52: it answers 7F 29 11), so a
# campaign that authenticates runs against an EDS build instead (EDS CI), and
# against a stub ECU in tests/test_authenticate.py.
_NEEDS_REAL_ECU = {"authenticate", "deauthenticate"}
# An example that is written for another configuration than the bundled one
# names it here (relative to core/): report_sample runs on the EDS basic_ecu
# configuration, as its README and generate.py do.
_OWN_CONFIG = {"report_sample": "tests/fixtures/basic_ecu_diagnostics_config.yaml",
               "periodic": "examples/periodic/robot_joint_controller_ecu_diagnostics_config.yaml"}


def _sim_can_run(campaign: Path) -> bool:
    jobs = yaml.safe_load(campaign.read_text())["jobs"].values()
    return not any(s.get("action") in _NEEDS_REAL_ECU for j in jobs for s in j["steps"])


_JOBS = [(c, j) for c in _CAMPAIGNS if _sim_can_run(c)
         for j in yaml.safe_load(c.read_text())["jobs"]]


@pytest.mark.skipif(not (_CORE / "examples").is_dir(), reason="needs a repo checkout (_repo_checkout)")
@pytest.mark.parametrize("campaign,job", _JOBS, ids=lambda v: v.name if isinstance(v, Path) else v)
def test_shipped_campaign_passes_virtual(campaign, job, monkeypatch):
    from xaloqi.runner import run_campaign
    from xaloqi.sim import EcuModel

    monkeypatch.chdir(_CORE)  # example paths (examples/.../firmware.bin) are relative to core/
    cfg_path = _CORE / _OWN_CONFIG[campaign.parent.name] if campaign.parent.name in _OWN_CONFIG else _CONFIG
    config = yaml.safe_load(cfg_path.read_text())
    config.update({k: v for k, v in yaml.safe_load(campaign.read_text()).items() if k != "jobs"})
    config["jobs"] = {job: yaml.safe_load(campaign.read_text())["jobs"][job]}
    results = asyncio.run(run_campaign(
        config=config, config_path=str(cfg_path), jobs_to_run=[job],
        interface="virtual", rx_id=0x7DF, tx_id=0x7E8, timeout=2.0, verbose=False, virtual=True,
        sim_model=EcuModel.from_config(config) if config.get("dids") else None))
    failed = [(s.index, s.action, s.error) for r in results for s in r.steps if not s.success]
    assert results and not failed, failed
