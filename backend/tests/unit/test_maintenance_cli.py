"""Scheduler entry point contracts without external services."""

import json

import pytest

from app import maintenance_cli
from app.services.maintenance import MaintenanceResult


@pytest.mark.parametrize("mode", ["reconcile", "daily"])
@pytest.mark.parametrize("status,failures,exit_code", [
    ("completed", 0, 0), ("busy", 0, 0), ("cooldown", 0, 0),
    ("work_budget_exhausted", 0, 0), ("dependency_unavailable", 1, 1), ("authority_lost", 0, 1),
])
def test_one_shot_uses_existing_global_engine(monkeypatch, capsys, mode, status, failures, exit_code):
    calls = []
    monkeypatch.setattr(maintenance_cli, "configure_secret_safe_worker_logging", lambda *_: None)

    def maintain(*, trigger):
        calls.append(trigger)
        return MaintenanceResult(trigger, status=status, failures=failures)

    monkeypatch.setattr(maintenance_cli, "maintain_shared", maintain)
    assert maintenance_cli.main([mode]) == exit_code
    assert calls == ["scheduled_" + mode]
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_scheduler_failure_never_discloses_connection_details(monkeypatch, capsys):
    monkeypatch.setattr(maintenance_cli, "configure_secret_safe_worker_logging", lambda *_: None)

    def fail(**kwargs):
        raise RuntimeError("synthetic-private-connection")

    monkeypatch.setattr(maintenance_cli, "maintain_shared", fail)
    assert maintenance_cli.main(["reconcile"]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "maintenance_failed"}
