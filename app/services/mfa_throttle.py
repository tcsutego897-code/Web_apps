from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import MfaAttemptBucket, MfaChallenge
from app.services.login_throttle import LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW

MFA_CHALLENGE_FAILURE_LIMIT = 5


def is_mfa_throttled(
    session: Session,
    bucket_hashes: tuple[str, str],
    *,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - LOGIN_FAILURE_WINDOW
    return (
        session.scalar(
            select(MfaAttemptBucket.bucket_hash)
            .where(
                MfaAttemptBucket.bucket_hash.in_(bucket_hashes),
                MfaAttemptBucket.failure_count >= LOGIN_FAILURE_LIMIT,
                MfaAttemptBucket.window_started_at > cutoff,
            )
            .limit(1)
        )
        is not None
    )


def record_mfa_failure(
    session: Session,
    bucket_hashes: tuple[str, str],
    challenge_hash: str | None,
    *,
    now: datetime | None = None,
) -> None:
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - LOGIN_FAILURE_WINDOW
    session.execute(
        delete(MfaAttemptBucket).where(
            MfaAttemptBucket.window_started_at <= cutoff
        )
    )
    table = MfaAttemptBucket.__table__
    dialect_name = session.get_bind().dialect.name
    if dialect_name == "sqlite":
        insert = sqlite_insert(table)
    elif dialect_name == "postgresql":
        insert = postgresql_insert(table)
    else:
        raise RuntimeError(f"Unsupported MFA throttle database: {dialect_name}")

    expired_window = table.c.window_started_at <= cutoff
    session.execute(
        insert.values(
            [
                {
                    "bucket_hash": bucket_hash,
                    "failure_count": 1,
                    "window_started_at": current_time,
                }
                for bucket_hash in bucket_hashes
            ]
        ).on_conflict_do_update(
            index_elements=[table.c.bucket_hash],
            set_={
                "failure_count": case(
                    (expired_window, 1),
                    else_=table.c.failure_count + 1,
                ),
                "window_started_at": case(
                    (expired_window, insert.excluded.window_started_at),
                    else_=table.c.window_started_at,
                ),
            },
        )
    )
    blocked = (
        session.scalar(
            select(MfaAttemptBucket.bucket_hash)
            .where(
                MfaAttemptBucket.bucket_hash.in_(bucket_hashes),
                MfaAttemptBucket.failure_count >= LOGIN_FAILURE_LIMIT,
                MfaAttemptBucket.window_started_at > cutoff,
            )
            .limit(1)
        )
        is not None
    )
    if challenge_hash is not None:
        consumed_at = (
            current_time
            if blocked
            else case(
                (
                    MfaChallenge.failure_count + 1
                    >= MFA_CHALLENGE_FAILURE_LIMIT,
                    current_time,
                ),
                else_=MfaChallenge.consumed_at,
            )
        )
        session.execute(
            update(MfaChallenge)
            .where(
                MfaChallenge.challenge_hash == challenge_hash,
                MfaChallenge.consumed_at.is_(None),
            )
            .values(
                failure_count=MfaChallenge.failure_count + 1,
                consumed_at=consumed_at,
            )
        )


def reset_mfa_failures(
    session: Session,
    bucket_hashes: tuple[str, str],
) -> None:
    session.execute(
        delete(MfaAttemptBucket).where(
            MfaAttemptBucket.bucket_hash.in_(bucket_hashes)
        )
    )


def consume_challenge(
    session: Session,
    challenge_hash: str,
    *,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(timezone.utc)
    result = session.execute(
        update(MfaChallenge)
        .where(
            MfaChallenge.challenge_hash == challenge_hash,
            MfaChallenge.consumed_at.is_(None),
            MfaChallenge.expires_at > current_time,
            MfaChallenge.failure_count < MFA_CHALLENGE_FAILURE_LIMIT,
        )
        .values(consumed_at=current_time)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def expire_challenge(
    session: Session,
    challenge_hash: str,
    *,
    now: datetime | None = None,
) -> None:
    current_time = now or datetime.now(timezone.utc)
    session.execute(
        update(MfaChallenge)
        .where(
            MfaChallenge.challenge_hash == challenge_hash,
            MfaChallenge.consumed_at.is_(None),
            MfaChallenge.expires_at <= current_time,
        )
        .values(consumed_at=current_time)
        .execution_options(synchronize_session=False)
    )
