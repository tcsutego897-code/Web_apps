import re
import time

from httpx import AsyncClient, Response
from sqlalchemy.orm import Session

from app.models import MfaRecoveryCode, User, UserMfaCredential
from app.security import hash_password
from app.services.mfa import encrypt_totp_secret, recovery_code_hash

TEST_EMAIL = "importer@example.test"
TEST_PASSWORD = "Phase7-test-password"
TEST_PASSWORD_HASH = hash_password(TEST_PASSWORD)
TEST_ADMIN_MFA_SECRET = "JBSWY3DPEHPK3PXP"
TEST_ADMIN_RECOVERY_CODES = tuple(
    "-".join(f"{index:032X}"[offset : offset + 8] for offset in range(0, 32, 8))
    for index in range(1, 101)
)
_next_test_recovery_code = 0


def add_user(
    session: Session,
    *,
    email: str = TEST_EMAIL,
    role: str = "importer",
    mfa_enabled: bool = True,
) -> User:
    global _next_test_recovery_code
    user = User(
        email=email,
        password_hash=TEST_PASSWORD_HASH,
        role=role,
    )
    session.add(user)
    session.flush()
    if role == "admin" and mfa_enabled:
        _next_test_recovery_code = 0
        session.add(
            UserMfaCredential(
                user_id=user.id,
                secret_ciphertext=encrypt_totp_secret(
                    TEST_ADMIN_MFA_SECRET,
                    user.id,
                ),
                last_accepted_step=int(time.time() // 30) - 2,
            )
        )
        session.add_all(
            [
                MfaRecoveryCode(
                    user_id=user.id,
                    code_hash=recovery_code_hash(code),
                )
                for code in TEST_ADMIN_RECOVERY_CODES
            ]
        )
    session.commit()
    return user


async def sign_in(
    client: AsyncClient,
    *,
    email: str = TEST_EMAIL,
    password: str = TEST_PASSWORD,
    next_url: str = "/",
    complete_mfa: bool = True,
) -> Response:
    login_page = await client.get("/login", params={"next": next_url})
    token_match = re.search(
        r'name="csrf_token" value="([^"]+)"',
        login_page.text,
    )
    assert token_match is not None
    response = await client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "csrf_token": token_match.group(1),
            "next_url": next_url,
        },
        follow_redirects=False,
    )
    if (
        not complete_mfa
        or response.status_code != 303
        or response.headers.get("location") != "/mfa/verify"
    ):
        return response

    mfa_page = await client.get("/mfa/verify")
    if "name=\"code\"" not in mfa_page.text or "current_password" in mfa_page.text:
        return response
    mfa_token_match = re.search(
        r'name="csrf_token" value="([^"]+)"',
        mfa_page.text,
    )
    assert mfa_token_match is not None
    global _next_test_recovery_code
    recovery_code = TEST_ADMIN_RECOVERY_CODES[_next_test_recovery_code]
    _next_test_recovery_code += 1
    return await client.post(
        "/mfa/verify",
        data={
            "code": recovery_code,
            "csrf_token": mfa_token_match.group(1),
        },
        follow_redirects=False,
    )
