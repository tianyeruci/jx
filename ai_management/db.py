from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
# A full chat burst previously opened up to 15 connections but discarded
# ten on check-in. Keep the original ceiling and reuse those connections.
pool_options = (
    {"pool_size": 15, "max_overflow": 0, "pool_use_lifo": True}
    if settings.database_url.startswith("postgresql")
    else {}
)
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    hide_parameters=True,
    connect_args=connect_args,
    **pool_options,
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def get_session() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session


def create_schema() -> None:
    # Alembic is authoritative in production. This keeps local tests and the
    # development SQLite default immediately runnable.
    from . import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
