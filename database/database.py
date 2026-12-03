"""Database connection and session management."""

from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from core.config import settings
from core.logger import log
from database.models import Base


# Create async engine
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
)


@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, _connection_record):
    """Apply SQLite pragmas for better concurrency and integrity."""
    if not settings.DATABASE_URL.startswith("sqlite"):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()

# Create async session factory
async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False
)


def _migrate_sqlite_schema(connection) -> None:
    """Add new columns to existing SQLite databases (create_all won't)."""
    rows = connection.exec_driver_sql("PRAGMA table_info(users)").fetchall()
    existing_columns = {row[1] for row in rows}

    new_columns = {
        "trial_used": "BOOLEAN NOT NULL DEFAULT 0",
        "trial_used_at": "DATETIME",
        "subscription_expires_at": "DATETIME",
        "last_payment_at": "DATETIME",
        "is_imported": "BOOLEAN NOT NULL DEFAULT 0",
        "panel_client_id": "INTEGER",
    }

    for column, ddl in new_columns.items():
        if column not in existing_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE users ADD COLUMN {column} {ddl}"
            )

    # Payments keep only the Telegram message id of the forwarded proof.
    rows = connection.exec_driver_sql("PRAGMA table_info(payments)").fetchall()
    payment_columns = {row[1] for row in rows}
    payment_new_columns = {
        "proof_message_id": "INTEGER",
        "reject_reason": "TEXT",
        "recipient_user_id": "INTEGER",
        "group_id": "INTEGER",
    }
    for column, ddl in payment_new_columns.items():
        if column not in payment_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE payments ADD COLUMN {column} {ddl}"
            )
    if "recipient_user_id" in payment_columns or "recipient_user_id" in payment_new_columns:
        connection.exec_driver_sql(
            "UPDATE payments SET recipient_user_id = user_id WHERE recipient_user_id IS NULL"
        )

    # App hand-off gained device metadata for /api/v1 token issuance.
    rows = connection.exec_driver_sql(
        "PRAGMA table_info(app_link_sessions)"
    ).fetchall()
    handoff_columns = {row[1] for row in rows}
    handoff_new_columns = {
        "user_id": "INTEGER",
        "hwid": "VARCHAR(128)",
        "platform": "VARCHAR(32)",
        "device_name": "VARCHAR(128)",
    }
    for column, ddl in handoff_new_columns.items():
        if column not in handoff_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE app_link_sessions ADD COLUMN {column} {ddl}"
            )

    # Fix broken unique index created as lower('name') literal.
    try:
        idx_rows = connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='payment_groups'"
        ).fetchall()
    except Exception:
        idx_rows = []
    for idx_name, idx_sql in idx_rows:
        if idx_name != "ix_payment_groups_name_lower":
            continue
        normalized = " ".join(str(idx_sql or "").lower().split())
        if "lower('name')" in normalized or 'lower("name")' in normalized:
            dupes = connection.exec_driver_sql(
                "SELECT lower(name), COUNT(*) c FROM payment_groups GROUP BY lower(name) HAVING c > 1"
            ).fetchall()
            if dupes:
                log.warning(f"Cannot auto-fix payment_groups lower-name index due to duplicates: {dupes}")
                break
            log.warning("Recreating broken ix_payment_groups_name_lower index")
            connection.exec_driver_sql("DROP INDEX IF EXISTS ix_payment_groups_name_lower")
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_payment_groups_name_lower ON payment_groups(lower(name))"
            )
            break


async def init_db():
    """Initialize database and create all tables."""
    try:
        # Ensure data directory exists
        db_path = settings.DATABASE_URL.replace("sqlite+aiosqlite:///", "")
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if settings.DATABASE_URL.startswith("sqlite"):
                await conn.run_sync(_migrate_sqlite_schema)
        
        log.info("Database initialized successfully")
    except Exception as e:
        log.error(f"Failed to initialize database: {e}")
        raise


async def get_session() -> AsyncSession:
    """Get database session."""
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
