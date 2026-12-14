from pathlib import Path
from io import StringIO

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def test_execution_migration_adds_authority_without_attributing_legacy_records():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    assert scripts.get_heads() == ["20261214_0019"]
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


def test_analysis_visibility_migration_round_trip():
    from app.db.models.account import AnalysisReservation

    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    revision = scripts.get_revision("head")
    assert (revision.revision, revision.down_revision) == ("20261214_0019", "20261214_0018")
    archived = AnalysisReservation.__table__.c.archived_at
    assert archived.nullable and archived.type.timezone and archived.server_default is None
    for dialect in ("sqlite", "postgresql"):
        sql = StringIO()
        context = MigrationContext.configure(dialect_name=dialect, opts={"as_sql": True, "output_buffer": sql})
        with Operations.context(context):
            revision.module.upgrade()
            revision.module.downgrade()
        assert "ADD COLUMN archived_at" in sql.getvalue()
        assert "DROP COLUMN archived_at" in sql.getvalue()
        if dialect == "postgresql":
            assert "TIMESTAMP WITH TIME ZONE" in sql.getvalue()
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE analysis_reservations (id TEXT PRIMARY KEY, state TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO analysis_reservations VALUES ('historical', 'needs_reconciliation')"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
        assert connection.execute(text("SELECT * FROM analysis_reservations")).one() == (
            "historical", "needs_reconciliation", None,
        )
        connection.execute(text("UPDATE analysis_reservations SET archived_at = CURRENT_TIMESTAMP"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
        assert connection.execute(text("SELECT * FROM analysis_reservations")).one() == (
            "historical", "needs_reconciliation",
        )
    engine.dispose()


def test_receipt_migration_preserves_historical_evidence_without_backfill():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    revision = scripts.get_revision("20261211_0016")
    assert (revision.revision, revision.down_revision) == ("20261211_0016", "20261210_0015")
    sql = StringIO()
    postgres = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})
    with Operations.context(postgres):
        revision.module.upgrade()
        revision.module.downgrade()
    assert "CREATE TABLE extraction_receipts" in sql.getvalue()
    assert "ADD COLUMN index_publication_digest VARCHAR(64)" in sql.getvalue()
    assert "DROP TABLE extraction_receipts" in sql.getvalue()
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))
        connection.execute(text("CREATE TABLE ingestion_jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL)"))
        connection.execute(text("CREATE TABLE analysis_reservations (id TEXT PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE metadata_snapshots (id TEXT PRIMARY KEY)"))
        connection.execute(text("INSERT INTO ingestion_jobs VALUES ('historic-job', 'READY')"))
        connection.execute(text("INSERT INTO analysis_reservations VALUES ('reservation')"))
        connection.execute(text("INSERT INTO metadata_snapshots VALUES ('snapshot')"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
        assert connection.execute(text("SELECT COUNT(*) FROM extraction_receipts")).scalar_one() == 0
        assert connection.execute(text("SELECT index_publication_digest FROM ingestion_jobs")).scalar_one() is None
        insert = text(
            "INSERT INTO extraction_receipts VALUES (:job, :slot, 'reservation', 'snapshot', "
            ":generation, 'fingerprint', false, CURRENT_TIMESTAMP)"
        )
        connection.execute(insert, {"job": "historic-job", "slot": "content_1", "generation": 1})
        for job, slot, generation in [
            ("historic-job", "content_1", 1), ("unknown-job", "content_1", 1),
            ("historic-job", "wrong-slot", 1), ("historic-job", "content_2", 0),
        ]:
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(insert, {"job": job, "slot": slot, "generation": generation})
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
        assert not inspect(connection).has_table("extraction_receipts")
        assert connection.execute(text("SELECT * FROM ingestion_jobs")).one() == ("historic-job", "READY")
        assert connection.execute(text("SELECT id FROM metadata_snapshots")).scalar_one() == "snapshot"
        assert connection.execute(text("SELECT id FROM analysis_reservations")).scalar_one() == "reservation"
    engine.dispose()


def test_recovery_migration_preserves_financial_and_execution_history():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    revision = scripts.get_revision("20261211_0017")
    assert (revision.revision, revision.down_revision) == ("20261211_0017", "20261211_0016")
    sql = StringIO()
    postgres = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})
    with Operations.context(postgres):
        revision.module.upgrade()
        revision.module.downgrade()
    assert "CREATE INDEX ix_dispatch_outbox_due" in sql.getvalue()
    assert "DROP COLUMN next_attempt_at" in sql.getvalue()

    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE ingestion_jobs (id TEXT PRIMARY KEY, status TEXT, execution_generation BIGINT)"))
        connection.execute(text("CREATE TABLE dispatch_outbox (id TEXT PRIMARY KEY, state TEXT, attempts INT, created_at DATETIME)"))
        connection.execute(text("CREATE TABLE extraction_receipts (job_id TEXT PRIMARY KEY, execution_generation BIGINT)"))
        connection.execute(text("CREATE TABLE analysis_reservations (id TEXT PRIMARY KEY, state TEXT)"))
        connection.execute(text("INSERT INTO ingestion_jobs VALUES ('old', 'READY', 2)"))
        connection.execute(text("INSERT INTO dispatch_outbox VALUES ('old', 'claimed', 2, CURRENT_TIMESTAMP)"))
        connection.execute(text("INSERT INTO extraction_receipts VALUES ('old', 1)"))
        connection.execute(text("INSERT INTO analysis_reservations VALUES ('old', 'completed')"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
        assert connection.execute(text("SELECT extraction_generation FROM ingestion_jobs")).scalar_one() is None
        assert connection.execute(text("SELECT next_attempt_at, attempts FROM dispatch_outbox")).one() == (None, 2)
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("UPDATE ingestion_jobs SET extraction_generation=3"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
        assert connection.execute(text("SELECT * FROM ingestion_jobs")).one() == ("old", "READY", 2)
        assert connection.execute(text("SELECT state, attempts FROM dispatch_outbox")).one() == ("claimed", 2)
        assert connection.execute(text("SELECT * FROM extraction_receipts")).one() == ("old", 1)
        assert connection.execute(text("SELECT * FROM analysis_reservations")).one() == ("old", "completed")
    engine.dispose()


def test_maintenance_migration_round_trip_preserves_history():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    revision = scripts.get_revision("20261214_0018")
    assert (revision.revision, revision.down_revision) == ("20261214_0018", "20261211_0017")
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        for table, column, value in (
            ("ingestion_jobs", "status", "FAILED"),
            ("provider_operations", "state", "completed"),
            ("analysis_reservations", "state", "needs_reconciliation"),
        ):
            connection.execute(text(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, {column} TEXT NOT NULL)"))
            connection.execute(text(f"INSERT INTO {table} VALUES ('historical', :value)"), {"value": value})
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
        assert connection.execute(text("SELECT COUNT(*) FROM maintenance_claims")).scalar_one() == 0
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("INSERT INTO maintenance_claims VALUES ('scope', 'token', NULL, CURRENT_TIMESTAMP, '{}')"))
        for name, table, _ in revision.module.INDEXES:
            assert name in {row["name"] for row in inspect(connection).get_indexes(table)}
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
        assert not inspect(connection).has_table("maintenance_claims")
        assert connection.execute(text("SELECT state FROM analysis_reservations")).scalar_one() == "needs_reconciliation"
        assert connection.execute(text("SELECT state FROM provider_operations")).scalar_one() == "completed"
        assert connection.execute(text("SELECT status FROM ingestion_jobs")).scalar_one() == "FAILED"
    engine.dispose()
