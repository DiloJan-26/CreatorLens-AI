from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def test_execution_migration_adds_authority_without_attributing_legacy_records():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    assert scripts.get_heads() == ["20261210_0015"]
    revision = scripts.get_revision("20261210_0015")
    assert revision.down_revision == "20261115_0014"
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE ingestion_jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL, completed_at TEXT)"))
        connection.execute(text("CREATE TABLE evidence_chunks (id TEXT PRIMARY KEY, qdrant_point_id TEXT)"))
        connection.execute(text("CREATE TABLE provider_operations (id TEXT PRIMARY KEY, state TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO ingestion_jobs VALUES ('legacy-terminal', 'READY', 'historical'), ('legacy-active', 'EXTRACTING_METADATA', NULL)"))
        connection.execute(text("INSERT INTO provider_operations VALUES ('historical-operation', 'needs_reconciliation')"))
        connection.execute(text("INSERT INTO evidence_chunks VALUES ('legacy', 'legacy-point')"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
        rows = connection.execute(text(
            "SELECT id, status, completed_at, execution_generation, lease_expires_at, execution_deadline_at "
            "FROM ingestion_jobs ORDER BY id"
        )).all()
        assert rows == [
            ("legacy-active", "EXTRACTING_METADATA", None, 0, None, None),
            ("legacy-terminal", "READY", "historical", 0, None, None),
        ]
        assert "ix_ingestion_jobs_active_lease" in {index["name"] for index in inspect(connection).get_indexes("ingestion_jobs")}
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE ingestion_jobs SET execution_generation = -1"))
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE ingestion_jobs SET lease_expires_at = '2026-12-10'"))
        connection.execute(text("INSERT INTO evidence_chunks VALUES ('owned', 'owned-point', 'namespace')"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
        assert connection.execute(text("SELECT * FROM evidence_chunks ORDER BY id")).all() == [
            ("legacy", "legacy-point"), ("owned", None),
        ]
        assert connection.execute(text("SELECT * FROM provider_operations")).one() == ("historical-operation", "needs_reconciliation")
        assert connection.execute(text("SELECT status, completed_at FROM ingestion_jobs WHERE id = 'legacy-terminal'")).one() == (
            "READY", "historical",
        )
    engine.dispose()
