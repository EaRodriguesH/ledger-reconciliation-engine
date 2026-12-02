"""SQLite/SQLAlchemy engine and session helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def build_sqlite_url(db_path: str | Path) -> str:
    """Build a SQLAlchemy SQLite URL from a file path or ':memory:'."""
    raw = str(db_path)
    if raw == ":memory:":
        return "sqlite:///:memory:"
    if raw.startswith("sqlite:///"):
        return raw
    resolved = Path(raw).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{resolved.as_posix()}"


def create_db_engine(db_url: str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine with SQLite foreign keys and WAL enabled when appropriate."""
    is_memory = db_url == "sqlite:///:memory:"
    connect_args: dict[str, Any] = {}
    kwargs: dict[str, Any] = {"echo": echo, "future": True}

    if db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        if is_memory:
            kwargs["poolclass"] = StaticPool

    engine = create_engine(db_url, connect_args=connect_args, **kwargs)

    if db_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a typed SQLAlchemy session factory."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
