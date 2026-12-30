"""What the CI evals job leans on: the deterministic path calls no model, a
failed item fails the command, and reports do not overwrite each other."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from understory.cli import app
from understory.harness.evals import EvalReport, write_report
from understory.tenant import tenants_dir


def _no_model(monkeypatch) -> None:
    """Take the keys away and make building an agent an error."""
    for key in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("the deterministic path built a model agent")

    monkeypatch.setattr("understory.harness.agent.build_agent", refuse)
    monkeypatch.setattr("understory.harness.evals.run_evals", refuse)


def _copy(tmp_path: Path) -> Path:
    tenant = tmp_path / "alpenglow"
    # The compile cache comes along, so a warm checkout stays fast.
    shutil.copytree(tenants_dir() / "alpenglow", tenant, ignore=shutil.ignore_patterns(".evals"))
    return tenant


@pytest.mark.fake_db
@pytest.mark.metricflow
@pytest.mark.parametrize("golden_set", ["trap", "realistic", "multiturn"])
def test_deterministic_eval_passes_with_no_model(alpenglow_db, tmp_path, monkeypatch, golden_set):
    _no_model(monkeypatch)
    tenant = _copy(tmp_path)
    args = ["eval", "--tenant", str(tenant), "--deterministic", "--set", golden_set]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    [report] = (tenant / ".evals").glob("*.json")
    assert report.name.endswith(f"-none-{golden_set}.json")


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_a_failed_item_fails_the_command(alpenglow_db, tmp_path, monkeypatch):
    _no_model(monkeypatch)
    tenant = _copy(tmp_path)
    golden = tenant / "golden" / "realistic.yml"
    text = golden.read_text()
    assert "numbers: [627282.15]" in text
    golden.write_text(text.replace("numbers: [627282.15]", "numbers: [1.0]"))
    args = ["eval", "--tenant", str(tenant), "--deterministic", "--set", "realistic", "--no-write"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "net_revenue_2024_09" in result.output


def test_reports_in_the_same_second_do_not_overwrite(tmp_path):
    now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
    report = EvalReport(
        tenant="t", mode="deterministic", model="none", items=[], started_at=now, finished_at=now
    )
    trap = write_report(report, tmp_path, "trap")
    realistic = write_report(report, tmp_path, "realistic")
    again = write_report(report, tmp_path, "realistic")
    assert trap.name.endswith("-none-trap.json")
    assert realistic.name.endswith("-none-realistic.json")
    assert again.name.endswith("-none-realistic-2.json")
    assert len({trap, realistic, again}) == 3
    assert len(list((tmp_path / ".evals").glob("*.json"))) == 3
