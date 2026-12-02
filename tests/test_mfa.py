import asyncio
import re
import time
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlite3 import Connection
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.config import get_settings
from app.cli import main as cli_main
from app.database import Base
from app.main import app
from app.models import (
    AuditEvent,
    MfaAttemptBucket,
    MfaChallenge,
    MfaRecoveryCode,
    UserMfaCredential,
)
from app.services.mfa import (
    TOTP_PERIOD_SECONDS,
    decrypt_totp_secret,
    encrypt_totp_secret,
    matching_totp_step,
    recovery_code_hash,
    totp_code,
)
from app.security import get_optional_user
from tests.security_helpers import (
    TEST_ADMIN_MFA_SECRET,
    TEST_EMAIL,
    TEST_PASSWORD,
    TEST_ADMIN_RECOVERY_CODES,
    add_user,
)


@pytest.fixture
def mfa_database(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'mfa.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: Connection, _record: object) -> None:
        del _record
        connection.execute("PRAGMA foreign_keys = ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        add_user(session, email=TEST_EMAIL, role="admin")
        add_user(
            session,
            email="new-admin@example.test",
            role="admin",
            mfa_enabled=False,
        )
    yield engine
    engine.dispose()


def _csrf_token(page: httpx.Response) -> str:
    token_match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token_match is not None
    return token_match.group(1)


async def _login(
    client: httpx.AsyncClient,
    *,
    email: str = TEST_EMAIL,
    password: str = TEST_PASSWORD,
) -> httpx.Response:
    page = await client.get("/login")
    return await client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "csrf_token": _csrf_token(page),
            "next_url": "/",
        },
        follow_redirects=False,
    )


async def _complete_with_code(
    client: httpx.AsyncClient,
    code: str,
    *,
    current_password: str | None = None,
) -> httpx.Response:
    page = await client.get("/mfa/verify")
    form_data = {
        "code": code,
        "csrf_token": _csrf_token(page),
    }
    if current_password is not None:
        form_data["current_password"] = current_password
    return await client.post(
        "/mfa/verify",
        data=form_data,
        follow_redirects=False,
    )


def _mfa_patches(engine: Engine):
    return (
        patch("app.routers.auth.get_engine", return_value=engine),
        patch("app.routers.mfa.get_engine", return_value=engine),
        patch("app.routers.admin.get_engine", return_value=engine),
        patch("app.security.get_engine", return_value=engine),
    )


def _patch_mfa_engines(engine: Engine) -> ExitStack:
    stack = ExitStack()
    for engine_patch in _mfa_patches(engine):
        stack.enter_context(engine_patch)
    return stack


def test_totp_encryption_and_time_window_replay_guard() -> None:
    now = datetime.now(timezone.utc)
    current_step = int(now.timestamp()) // TOTP_PERIOD_SECONDS
    current_code = totp_code(TEST_ADMIN_MFA_SECRET, current_step)
    ciphertext = encrypt_totp_secret(TEST_ADMIN_MFA_SECRET, 12)

    assert TEST_ADMIN_MFA_SECRET not in ciphertext
    assert decrypt_totp_secret(ciphertext, 12) == TEST_ADMIN_MFA_SECRET
    assert matching_totp_step(
        TEST_ADMIN_MFA_SECRET,
        current_code,
        last_accepted_step=current_step - 1,
        now=now,
    ) == current_step
    assert matching_totp_step(
        TEST_ADMIN_MFA_SECRET,
        current_code,
        last_accepted_step=current_step,
        now=now,
    ) is None


def test_legacy_or_reset_admin_sessions_are_rejected(
    mfa_database: Engine,
) -> None:
    legacy_request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/admin/users",
            "headers": [],
            "session": {"user_id": 1},
        }
    )
    reset_request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/admin/users",
            "headers": [],
            "session": {"user_id": 2, "mfa_verified": True},
        }
    )
    with patch("app.security.get_engine", return_value=mfa_database):
        assert get_optional_user(legacy_request) is None
        assert get_optional_user(reset_request) is None
    assert legacy_request.session == {}
    assert reset_request.session == {}


def test_admin_login_requires_totp_and_rejects_reuse(
    mfa_database: Engine,
) -> None:
    async def run() -> tuple[
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
    ]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            login = await _login(client)
            assert login.headers["location"] == "/mfa/verify"
            protected_before_mfa = await client.get("/admin/users")
            code = totp_code(
                TEST_ADMIN_MFA_SECRET,
                int(time.time()) // TOTP_PERIOD_SECONDS,
            )
            accepted = await _complete_with_code(client, code)
            protected_after_mfa = await client.get("/admin/users")

            next_login = await _login(client)
            assert next_login.headers["location"] == "/mfa/verify"
            replay = await _complete_with_code(client, code)
            return protected_before_mfa, accepted, protected_after_mfa, replay

    with _patch_mfa_engines(mfa_database):
        protected_before_mfa, accepted, protected_after_mfa, replay = asyncio.run(run())

    assert protected_before_mfa.status_code == 303
    assert accepted.status_code == 303
    assert protected_after_mfa.status_code == 200
    assert replay.status_code == 401
    with Session(mfa_database) as session:
        success = session.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "auth.mfa",
                AuditEvent.result == "totp",
            )
        )
        assert success is not None
        assert session.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "auth.mfa",
                AuditEvent.result == "failure",
            )
        ) is not None


def test_unenrolled_admin_must_complete_enrollment_before_login(
    mfa_database: Engine,
) -> None:
    async def run() -> tuple[
        httpx.Response,
        httpx.Response,
        str,
        httpx.Response,
        httpx.Response,
        tuple[str, ...],
    ]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            login = await _login(client, email="new-admin@example.test")
            challenge_page = await client.get("/mfa/verify")
            denied_page = await client.get("/admin/users")
            setup = await client.post(
                "/mfa/setup",
                data={
                    "csrf_token": _csrf_token(challenge_page),
                    "current_password": TEST_PASSWORD,
                },
                follow_redirects=False,
            )
            secret_match = re.search(r"<code>([A-Z2-7]+)</code>", setup.text)
            assert secret_match is not None
            secret = secret_match.group(1)
            code = totp_code(secret, int(time.time()) // TOTP_PERIOD_SECONDS)
            enrolled = await _complete_with_code(
                client,
                code,
                current_password=TEST_PASSWORD,
            )
            admin_page = await client.get("/admin/users")
            recovery_codes = tuple(
                re.findall(r"<li><code>([A-F0-9-]+)</code></li>", enrolled.text)
            )
            return login, denied_page, secret, enrolled, admin_page, recovery_codes

    with _patch_mfa_engines(mfa_database):
        login, denied_page, secret, enrolled, admin_page, recovery_codes = asyncio.run(
            run()
        )

    assert login.status_code == 303
    assert login.headers["location"] == "/mfa/verify"
    assert denied_page.status_code == 303
    assert enrolled.status_code == 200
    assert "一度だけ使用できます" in enrolled.text
    assert len(recovery_codes) == 10
    assert admin_page.status_code == 200
    with Session(mfa_database) as session:
        user = session.scalar(
            select(UserMfaCredential).where(
                UserMfaCredential.secret_ciphertext.contains(secret)
            )
        )
        assert user is None
        credential = session.get(UserMfaCredential, 2)
        assert credential is not None
        assert secret not in credential.secret_ciphertext
        codes = session.scalars(
            select(MfaRecoveryCode).where(MfaRecoveryCode.user_id == 2)
        ).all()
        assert len(codes) == 10
        assert {recovery_code_hash(code) for code in recovery_codes} == {
            row.code_hash for row in codes
        }
        assert session.scalar(
            select(AuditEvent).where(AuditEvent.action == "mfa.enabled")
        ) is not None


def test_recovery_code_is_single_use_and_device_bound(
    mfa_database: Engine,
) -> None:
    async def run() -> tuple[
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
    ]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"user-agent": "mfa-test-browser"},
            follow_redirects=False,
        ) as client:
            login = await _login(client)
            copied_cookie = client.cookies.get("akashic_session")
            other_device = httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"user-agent": "different-device"},
                follow_redirects=False,
            )
            other_device.cookies.set("akashic_session", copied_cookie)
            copied_result = await other_device.get("/mfa/verify")
            await other_device.aclose()

            recovery_code = TEST_ADMIN_RECOVERY_CODES[0]
            accepted = await _complete_with_code(client, recovery_code)
            second_login = await _login(client)
            reused = await _complete_with_code(client, recovery_code)
            return login, copied_result, accepted, second_login, reused

    with _patch_mfa_engines(mfa_database):
        login, copied_result, accepted, second_login, reused = asyncio.run(run())

    assert login.headers["location"] == "/mfa/verify"
    assert copied_result.status_code == 303
    assert copied_result.headers["location"].startswith("/login")
    assert accepted.status_code == 303
    assert second_login.headers["location"] == "/mfa/verify"
    assert reused.status_code == 401
    with Session(mfa_database) as session:
        code = session.scalar(
            select(MfaRecoveryCode).where(
                MfaRecoveryCode.code_hash
                == recovery_code_hash(TEST_ADMIN_RECOVERY_CODES[0])
            )
        )
        assert code is not None
        assert code.used_at is not None


def test_recovery_codes_require_password_and_totp_to_regenerate(
    mfa_database: Engine,
) -> None:
    async def run() -> tuple[httpx.Response, tuple[str, ...]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            await _login(client)
            await _complete_with_code(client, TEST_ADMIN_RECOVERY_CODES[1])
            account_page = await client.get("/account")
            code = totp_code(
                TEST_ADMIN_MFA_SECRET,
                int(time.time()) // TOTP_PERIOD_SECONDS,
            )
            response = await client.post(
                "/account/mfa/recovery-codes",
                data={
                    "csrf_token": _csrf_token(account_page),
                    "current_password": TEST_PASSWORD,
                    "code": code,
                },
                follow_redirects=False,
            )
            new_codes = tuple(
                re.findall(r"<li><code>([A-F0-9-]+)</code></li>", response.text)
            )
            return response, new_codes

    with _patch_mfa_engines(mfa_database):
        response, new_codes = asyncio.run(run())

    assert response.status_code == 200
    assert len(new_codes) == 10
    with Session(mfa_database) as session:
        rows = session.scalars(
            select(MfaRecoveryCode).where(MfaRecoveryCode.user_id == 1)
        ).all()
        assert {row.code_hash for row in rows} == {
            recovery_code_hash(code) for code in new_codes
        }
        assert recovery_code_hash(TEST_ADMIN_RECOVERY_CODES[1]) not in {
            row.code_hash for row in rows
        }
        assert session.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "mfa.recovery_codes",
                AuditEvent.result == "regenerated",
            )
        ) is not None


def test_operator_mfa_reset_is_authenticated_and_audited(
    mfa_database: Engine,
) -> None:
    with (
        patch("app.cli.get_engine", return_value=mfa_database),
        patch("app.cli.getpass.getpass", return_value=TEST_PASSWORD),
        patch("builtins.input", return_value=TEST_EMAIL),
        patch(
            "sys.argv",
            [
                "app.cli",
                "reset-admin-mfa",
                "--operator-email",
                TEST_EMAIL,
                "--target-email",
                TEST_EMAIL,
            ],
        ),
    ):
        assert cli_main() == 0

    with Session(mfa_database) as session:
        assert session.get(UserMfaCredential, 1) is None
        assert session.scalar(
            select(MfaRecoveryCode).where(MfaRecoveryCode.user_id == 1)
        ) is None
        audit_event = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "mfa.operator_reset")
        )
        assert audit_event is not None
        assert audit_event.actor_id == 1
        assert audit_event.target_id == 1


def test_mfa_expiry_and_persistent_failure_limit(
    mfa_database: Engine,
) -> None:
    async def run() -> tuple[httpx.Response, list[httpx.Response], httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            login = await _login(client)
            with Session(mfa_database) as session:
                challenge = session.scalar(select(MfaChallenge))
                assert challenge is not None
                session.execute(
                    update(MfaChallenge)
                    .where(MfaChallenge.challenge_hash == challenge.challenge_hash)
                    .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
                )
                session.commit()
            expired = await client.get("/mfa/verify")

            failures: list[httpx.Response] = []
            for _ in range(5):
                challenge_response = await _login(client)
                assert challenge_response.status_code == 303
                failures.append(await _complete_with_code(client, "not-valid"))
            throttled = await _login(client)
            return expired, failures, throttled

    with _patch_mfa_engines(mfa_database):
        expired, failures, throttled = asyncio.run(run())

    assert expired.status_code == 303
    assert expired.headers["location"] == "/login?mfa_expired=1"
    assert all(response.status_code in {401, 303} for response in failures)
    assert throttled.status_code == 429
    with Session(mfa_database) as session:
        buckets = session.scalars(select(MfaAttemptBucket)).all()
        challenges = session.scalars(select(MfaChallenge)).all()
        assert len(buckets) == 2
        assert all(bucket.failure_count == 5 for bucket in buckets)
        assert all(challenge.consumed_at is not None for challenge in challenges)


def test_missing_mfa_encryption_key_fails_closed(
    mfa_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MFA_ENCRYPTION_KEY", "")
    get_settings.cache_clear()

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            return await _login(client)

    with _patch_mfa_engines(mfa_database):
        response = asyncio.run(run())

    assert response.status_code == 503
    assert "MFA" in response.text
