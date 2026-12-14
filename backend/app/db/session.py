from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import logging

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import OperationalError, TimeoutError

from app.core.failures import Failure, classify_failure
from app.core.logging import report_failure

from app.core.config import get_settings


logger = logging.getLogger(__name__)
_maintenance_sql = ContextVar("maintenance_sql", default=False)


@contextmanager
def maintenance_sql_limits():
    token = _maintenance_sql.set(True)
    try:
        yield
    finally:
        _maintenance_sql.reset(token)


class DatabaseConfigurationError(RuntimeError):
    """Raised when PostgreSQL persistence is requested without a database URL."""


def is_database_configured() -> bool:
    return get_settings().sqlalchemy_database_url() is not None


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    database_url = settings.sqlalchemy_database_url()
    if database_url is None:
        raise DatabaseConfigurationError("DATABASE_URL is not configured.")

    return create_engine(
        database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle_seconds,
        connect_args={"connect_timeout": settings.db_connect_timeout_seconds},
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@contextmanager
def database_session(*, purpose: str = "transaction") -> Iterator[Session]:
    try:
        session = get_session_factory()()
    except Exception as exc:
        report_failure(logger, "database.session_failed",
                       Failure("DATABASE_UNAVAILABLE", "database", purpose, "Database access is unavailable."), exc)
        raise
    failed = False
    try:
        if _maintenance_sql.get() and session.get_bind().dialect.name == "postgresql":
            session.execute(text("SET LOCAL lock_timeout = '1500ms'"))
            session.execute(text("SET LOCAL statement_timeout = '3500ms'"))
        yield session
        session.commit()
    except BaseException as exc:
        failed = True
        if isinstance(exc, Exception):
            code = "DATABASE_UNAVAILABLE" if isinstance(exc, (OperationalError, TimeoutError)) else "PERSISTENCE_FAILED"
            failure = classify_failure(exc, Failure(code, "database", purpose, "Database work failed."))
            report_failure(logger, "database.transaction_aborted", failure, exc,
                           level=logging.DEBUG if failure.status and failure.status < 500 else logging.ERROR)
        try:
            session.rollback()
        except Exception as cleanup:
            report_failure(logger, "database.rollback_failed",
                           Failure("ROLLBACK_FAILED", "database", purpose, "Database rollback failed."), cleanup)
        raise
    finally:
        try:
            session.close()
        except Exception as cleanup:
            report_failure(logger, "database.close_failed",
                           Failure("SESSION_CLOSE_FAILED", "database", purpose, "Database session cleanup failed."), cleanup)
            if not failed:
                raise
