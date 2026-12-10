"""Alembic SQL rendering exercises the logging boundary without a database."""

import io
import json
import logging
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.core import config as app_config
from app.core.failures import Failure
from app.core.logging import SafeEventFormatter, diagnostic_scope, report_failure
from app.workers import job_runtime


BACKEND = Path(__file__).resolve().parents[2]
INI = BACKEND / "alembic.ini"
TEST_URL = "postgresql://offline.invalid/creatorlens_test"
INITIAL_REVISION = "20261005_0001"


def test_programmatic_upgrade_preserves_existing_logging(monkeypatch, caplog):
    settings = app_config.Settings(_env_file=None, ENVIRONMENT="test", TEST_DATABASE_URL=TEST_URL)
    monkeypatch.setattr(app_config, "get_settings", lambda: settings)
    caplog.set_level(logging.INFO)
    logger = job_runtime.logger
    root = logging.getLogger()
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    secret = "synthetic-log-secret"
    formatter = SafeEventFormatter("worker", (secret,))
    handler.setFormatter(formatter)
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, handler])

    def logging_state():
        return [
            (tuple(item.handlers), item.disabled, item.level, item.propagate)
            for item in (root, logger, logging.getLogger("alembic.runtime.migration"))
        ]

    before = logging_state()
    sql = io.StringIO()
    migration = Config(INI, cmd_opts=Namespace(x=["database=test"]), output_buffer=sql)
    with diagnostic_scope(job_id="fixture-job"):
        report_failure(logger, "fixture.before_migration", Failure("BEFORE_MIGRATION", "worker", "test", "Before migration."))
        command.upgrade(migration, INITIAL_REVISION, sql=True)
        report_failure(logger, "fixture.after_migration", Failure("AFTER_MIGRATION", "worker", "test", secret))

    assert [record.failure.code for record in caplog.records if hasattr(record, "failure")] == [
        "BEFORE_MIGRATION", "AFTER_MIGRATION",
    ]
    assert logging_state() == before
    assert handler.formatter is formatter
    assert any(record.name == "alembic.runtime.migration" and "Running upgrade" in record.getMessage()
               for record in caplog.records)
    assert "CREATE TABLE" in sql.getvalue()
    payload = json.loads(output.getvalue().splitlines()[-1])
    assert (payload["event"], payload["code"], payload["job_id"], payload["role"], payload["description"]) == (
        "fixture.after_migration", "AFTER_MIGRATION", "fixture-job", "worker", "[redacted]",
    )
    assert secret not in output.getvalue()


def test_standalone_alembic_keeps_migration_diagnostics(tmp_path):
    environment = {
        **os.environ,
        "ENVIRONMENT": "test",
        "TEST_DATABASE_URL": TEST_URL,
        "PYTHONPATH": str(BACKEND),
    }
    result = subprocess.run(
        [sys.executable, "-B", "-m", "alembic", "-c", str(INI), "-x", "database=test",
         "upgrade", INITIAL_REVISION, "--sql"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert "Running upgrade" in result.stderr
    assert INITIAL_REVISION in result.stderr
    assert "CREATE TABLE" in result.stdout
