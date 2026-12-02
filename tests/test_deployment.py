import os
import subprocess
import sys
from pathlib import Path
from sqlite3 import Connection

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError

from app.database import normalize_database_url

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "database_url",
    [
        "postgres://db-user:secret@db.example.com:5432/akashic",
        "postgresql://db-user:secret@db.example.com:5432/akashic",
    ],
)
def test_postgresql_urls_use_the_installed_psycopg_driver(
    database_url: str,
) -> None:
    normalized_url = normalize_database_url(database_url)

    assert normalized_url.startswith("postgresql+psycopg://")
    assert "secret@" in normalized_url


def test_sqlite_url_is_not_changed() -> None:
    database_url = "sqlite+pysqlite:///./test.db"

    assert normalize_database_url(database_url) == database_url


def test_migrations_apply_and_database_data_survives_reconnecting(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "deployed-app.db"
    database_url = f"sqlite+pysqlite:///{database_path}"
    environment = os.environ.copy()
    environment["DATABASE_URL"] = database_url

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "0003_import_row_issues"],
        cwd=PROJECT_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (email, password_hash, role) "
                "VALUES ('viewer@example.test', 'test-hash', 'viewer')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO datasets "
                "(name, source_filename, sheet_name, record_count) "
                "VALUES ('Legacy data', 'legacy.xlsx', 'Sheet1', 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO import_histories "
                "(source_filename, sheet_name, status, success_count, failure_count) "
                "VALUES ('legacy.xlsx', 'Sheet1', 'succeeded', 1, 0)"
            )
        )
    engine.dispose()

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    reopened_engine = create_engine(database_url)

    @event.listens_for(reopened_engine, "connect")
    def enable_foreign_keys(connection: Connection, _record: object) -> None:
        del _record
        connection.execute("PRAGMA foreign_keys = ON")

    try:
        with reopened_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (email, password_hash, role) "
                    "VALUES ('admin@example.test', 'test-hash', 'admin')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO user_invitations "
                    "(email, role, token_hash, expires_at) "
                    "VALUES ('invitee@example.test', 'viewer', :token_hash, "
                    "'2099-01-01 00:00:00')"
                ),
                {"token_hash": "a" * 64},
            )
        with reopened_engine.begin() as connection:
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            stored_email = connection.scalar(text("SELECT email FROM users"))
            stored_admin_role = connection.scalar(
                text("SELECT role FROM users WHERE email = 'admin@example.test'")
            )
            stored_invitation_email = connection.scalar(
                text("SELECT email FROM user_invitations")
            )
            stored_dataset_owner = connection.scalar(
                text("SELECT owner_id FROM datasets WHERE name = 'Legacy data'")
            )
            stored_history_owner = connection.scalar(
                text(
                    "SELECT owner_id FROM import_histories "
                    "WHERE source_filename = 'legacy.xlsx'"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO audit_events "
                    "(actor_id, action, target_type, target_id, result) "
                    "VALUES (1, 'auth.login', 'user', 1, 'success')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO user_mfa_credentials "
                    "(user_id, secret_ciphertext, last_accepted_step) "
                    "VALUES (1, 'encrypted-secret', 1)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO mfa_challenges "
                    "(challenge_hash, user_id, purpose, redirect_to, binding_hash, "
                    "failure_count, expires_at) "
                    "VALUES (:challenge_hash, 1, 'login', '/', :binding_hash, 0, "
                    "'2099-01-01 00:00:00')"
                ),
                {"challenge_hash": "c" * 64, "binding_hash": "b" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO mfa_recovery_codes (user_id, code_hash) "
                    "VALUES (1, :code_hash)"
                ),
                {"code_hash": "d" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO datasets "
                    "(owner_id, name, source_filename, sheet_name, record_count) "
                    "VALUES (2, 'Shared data', 'shared.xlsx', 'Sheet1', 0)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO dataset_shares (dataset_id, recipient_id) "
                    "VALUES (2, 1)"
                )
            )
        with pytest.raises(IntegrityError):
            with reopened_engine.begin() as connection:
                connection.execute(
                    text("UPDATE audit_events SET result = 'changed' WHERE id = 1")
                )
        with pytest.raises(IntegrityError):
            with reopened_engine.begin() as connection:
                connection.execute(text("DELETE FROM audit_events WHERE id = 1"))
        with pytest.raises(IntegrityError):
            with reopened_engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO users (email, password_hash, role) "
                        "VALUES ('VIEWER@example.test', 'another-hash', 'viewer')"
                    )
                )
        with reopened_engine.begin() as connection:
            connection.execute(text("DELETE FROM users WHERE id = 1"))
            remaining_credentials = connection.scalar(
                text("SELECT count(*) FROM user_mfa_credentials WHERE user_id = 1")
            )
            remaining_challenges = connection.scalar(
                text("SELECT count(*) FROM mfa_challenges WHERE user_id = 1")
            )
            remaining_recovery_codes = connection.scalar(
                text("SELECT count(*) FROM mfa_recovery_codes WHERE user_id = 1")
            )
            remaining_dataset_shares = connection.scalar(
                text("SELECT count(*) FROM dataset_shares WHERE recipient_id = 1")
            )
            retained_audit_actor = connection.scalar(
                text("SELECT actor_id FROM audit_events WHERE id = 1")
            )
    finally:
        reopened_engine.dispose()

    assert revision == "0008_dataset_sharing"
    assert stored_email == "viewer@example.test"
    assert stored_admin_role == "admin"
    assert stored_invitation_email == "invitee@example.test"
    assert stored_dataset_owner is None
    assert stored_history_owner is None
    assert remaining_credentials == 0
    assert remaining_challenges == 0
    assert remaining_recovery_codes == 0
    assert remaining_dataset_shares == 0
    assert retained_audit_actor == 1
