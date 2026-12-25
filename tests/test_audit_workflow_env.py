"""Every workflow step that runs audit_price_drift.py must hand it the stock limits the sync uses.

2026-12-25: the nightly ran the audit without PRICE_HOLD_MIN, so every night it put
the held expensive listings back on sale until the next sweep zeroed them again."""
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "audit_price_drift.py").read_text(encoding="utf-8")
NEEDED = [v for v in ("LISTING_STOCK_CAP", "PRICE_HOLD_MIN") if v in SCRIPT]


def audit_steps():
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if "audit_price_drift.py" in str(step.get("run") or ""):
                    env = {**(doc.get("env") or {}), **(job.get("env") or {}), **(step.get("env") or {})}
                    yield path.name, env


def test_every_audit_step_gets_the_stock_limits():
    steps = list(audit_steps())
    assert any(name == "nightly_reconcile.yml" for name, _ in steps)
    missing = [(name, var) for name, env in steps for var in NEEDED
               if env.get(var) != "${{ vars.%s }}" % var]
    assert not missing, missing
