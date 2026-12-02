import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import LoginAttemptBucket

LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)


def login_bucket_hashes(email: str, source: str) -> tuple[str, str]:
    settings = get_settings()
    key = (settings.session_secret_key or "development-login-throttle-key").encode()
    account_hash = hmac.new(
        key,
        b"account\0" + email.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    source_hash = hmac.new(
        key,
        b"source\0" + source.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return account_hash, source_hash


def is_login_throttled(
    session: Session,
    bucket_hashes: tuple[str, str],
    *,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - LOGIN_FAILURE_WINDOW
    return (
        session.scalar(
            select(LoginAttemptBucket.bucket_hash)
            .where(
                LoginAttemptBucket.bucket_hash.in_(bucket_hashes),
                LoginAttemptBucket.failure_count >= LOGIN_FAILURE_LIMIT,
                LoginAttemptBucket.window_started_at > cutoff,
            )
            .limit(1)
        )
        is not None
    )


def record_login_failure(
    session: Session,
    bucket_hashes: tuple[str, str],
    *,
    now: datetime | None = None,
) -> None:
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - LOGIN_FAILURE_WINDOW
    session.execute(
        delete(LoginAttemptBucket).where(
            LoginAttemptBucket.window_started_at <= cutoff
        )
    )
    table = LoginAttemptBucket.__table__
    dialect_name = session.get_bind().dialect.name
    if dialect_name == "sqlite":
        insert = sqlite_insert(table)
    elif dialect_name == "postgresql":
        insert = postgresql_insert(table)
    else:
        raise RuntimeError(f"Unsupported login throttle database: {dialect_name}")

    excluded = insert.excluded
    expired_window = table.c.window_started_at <= cutoff
    statement = insert.values(
        [
            {
                "bucket_hash": bucket_hash,
                "failure_count": 1,
                "window_started_at": current_time,
            }
            for bucket_hash in bucket_hashes
        ]
    )
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[table.c.bucket_hash],
            set_={
                "failure_count": case(
                    (expired_window, 1),
                    else_=table.c.failure_count + 1,
                ),
                "window_started_at": case(
                    (expired_window, excluded.window_started_at),
                    else_=table.c.window_started_at,
                ),
            },
        )
    )
