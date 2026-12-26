"""When OnBuy's hourly write limit stops the sweep, one more sweep is booked for after the reset.

2026-12-25 Kidoomi: a sync used all 240 writes of the hour, the sweep behind it got 429 on its first
call, and three sold-out products stayed on sale ~2.5 h until the next sync. The limit resets on the
clock hour, so sweep_retry.yml waits for it and runs the sweep again."""
import pathlib
import re

import yaml

import audit_price_drift as audit

ROOT = pathlib.Path(__file__).resolve().parent.parent
WF = ROOT / ".github" / "workflows"


def load(name):
    return yaml.safe_load((WF / name).read_text(encoding="utf-8"))


def test_the_script_flags_a_sweep_cut_short(tmp_path, monkeypatch):
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    audit.ask_for_retry()
    assert out.read_text(encoding="utf-8") == "sweep_retry=1\n"


def test_the_flag_is_silent_outside_github(monkeypatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    audit.ask_for_retry()        # must not raise


def test_the_rate_limit_stop_asks_for_the_retry():
    src = (ROOT / "audit_price_drift.py").read_text(encoding="utf-8")
    block = src[src.index("except RateLimitError:"):]
    block = block[:block.index("break")]
    assert "ask_for_retry()" in block


def test_the_sweep_workflow_books_the_retry():
    doc = load("audit_price_drift.yml")
    assert doc["permissions"]["actions"] == "write"
    steps = doc["jobs"]["audit"]["steps"]
    audit_step = next(s for s in steps if "audit_price_drift.py" in str(s.get("run") or ""))
    assert audit_step["id"] == "audit"
    book = steps[steps.index(audit_step) + 1]
    assert book["if"] == "steps.audit.outputs.sweep_retry == '1'"
    assert "gh workflow run sweep_retry.yml" in book["run"]


def test_the_retry_waits_outside_the_onbuy_slot_then_sweeps():
    doc = load("sweep_retry.yml")
    assert doc["concurrency"]["group"] != "onbuy-api"      # an hour's sleep must never hold the OnBuy slot
    assert doc["permissions"]["actions"] == "write"
    run = doc["jobs"]["retry"]["steps"][0]["run"]
    assert "3600 - now % 3600" in run                      # waits for the next clock hour
    assert run.index("sleep") < run.index("gh workflow run audit_price_drift.yml -f fix=yes")


def test_the_after_sync_guard_ignores_runs_outside_the_onbuy_slot():
    """A waiting Order Guard run made the guard skip the after-sync sweep (several syncs a day per store, seen 12-25)."""
    seen = 0
    for path in WF.glob("*.yml"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("queued=$(gh run list"):       # the "is the OnBuy slot busy" check
                seen += 1
                assert re.search(r'test\("Dispatcher\|Order Guard\|Sweep Retry"\) \| not', line), (path.name, line)
    assert seen
