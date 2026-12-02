import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_engine
from app.models import MfaChallenge, User, UserMfaCredential
from app.services.audit import record_audit_event
from app.services.login_throttle import (
    is_login_throttled,
    login_bucket_hashes,
    record_login_failure,
)
from app.services.mfa import (
    MFA_CHALLENGE_TTL,
    MFA_CHALLENGE_SESSION_KEY,
    MfaConfigurationError,
    challenge_binding_hash,
    decrypt_totp_secret,
    mfa_attempt_bucket_hashes,
    new_challenge_token,
    validate_mfa_encryption_key,
)
from app.services.mfa_throttle import is_mfa_throttled
from app.security import (
    CSRF_SESSION_KEY,
    SESSION_USER_KEY,
    dummy_password_hash,
    get_csrf_token,
    hash_password,
    safe_redirect_target,
    verify_csrf_token,
    verify_password,
)
from app.web import templates

router = APIRouter()
logger = logging.getLogger(__name__)
DUMMY_PASSWORD_HASH = dummy_password_hash()
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def render_login(
    request: Request,
    *,
    status_code: int = 200,
    error_message: str | None = None,
    success_message: str | None = None,
    next_url: str = "/",
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="pages/login.html",
        context={
            "app_name": get_settings().app_name,
            "csrf_token": get_csrf_token(request),
            "error_message": error_message,
            "success_message": success_message,
            "next_url": safe_redirect_target(next_url),
            "current_user": getattr(request.state, "current_user", None),
        },
        status_code=status_code,
    )


def render_registration(
    request: Request,
    *,
    status_code: int = 200,
    error_message: str | None = None,
    email: str = "",
    show_database_diagnostic: bool = False,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="pages/register.html",
        context={
            "app_name": get_settings().app_name,
            "csrf_token": get_csrf_token(request),
            "error_message": error_message,
            "email": email,
            "show_database_diagnostic": show_database_diagnostic,
            "current_user": getattr(request.state, "current_user", None),
        },
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse, name="login")
def login_page(
    request: Request,
    next_url: str = Query(default="/", alias="next"),
    account_deleted: bool = False,
    mfa_expired: bool = False,
) -> HTMLResponse:
    return render_login(
        request,
        next_url=next_url,
        success_message=(
            "退会処理が完了しました。アカウントと関連データを削除しました。"
            if account_deleted
            else None
        ),
        error_message=(
            "MFA確認の有効期限が切れました。もう一度ログインしてください。"
            if mfa_expired
            else None
        ),
    )


@router.get("/register", response_class=HTMLResponse, name="register")
def register_page(request: Request) -> HTMLResponse:
    return render_registration(request)


@router.post(
    "/register",
    response_class=HTMLResponse,
    response_model=None,
    name="register_submit",
)
def register_submit(
    request: Request,
    email: Annotated[str, Form(max_length=320)],
    password: Annotated[str, Form(max_length=1024)],
    password_confirmation: Annotated[str, Form(max_length=1024)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
) -> HTMLResponse | RedirectResponse:
    del _csrf_valid
    normalized_email = email.strip().casefold()
    if len(normalized_email) > 320 or not EMAIL_PATTERN.fullmatch(normalized_email):
        return render_registration(
            request,
            status_code=400,
            error_message="有効なメールアドレスを入力してください。",
            email=normalized_email,
        )
    if password != password_confirmation:
        return render_registration(
            request,
            status_code=400,
            error_message="パスワードが一致しません。",
            email=normalized_email,
        )
    try:
        password_hash = hash_password(password)
    except ValueError:
        return render_registration(
            request,
            status_code=400,
            error_message="パスワードは12〜1024文字で入力してください。",
            email=normalized_email,
        )

    try:
        with Session(get_engine()) as session:
            user = User(
                email=normalized_email,
                password_hash=password_hash,
                role="importer",
            )
            session.add(user)
            session.commit()
            user_id = user.id
    except IntegrityError as error:
        if "uq_users_email_lower" in str(error.orig):
            return render_registration(
                request,
                status_code=409,
                error_message="このメールアドレスは既に登録されています。",
                email=normalized_email,
            )
        logger.exception("Database constraint failed while registering an account")
        return render_registration(
            request,
            status_code=503,
            error_message="データベースへの保存に失敗しました。DB状態診断をご確認ください。",
            email=normalized_email,
            show_database_diagnostic=True,
        )
    except SQLAlchemyError:
        logger.exception("Could not register a new account")
        return render_registration(
            request,
            status_code=503,
            error_message="アカウントを作成できません。DB状態診断をご確認ください。",
            email=normalized_email,
            show_database_diagnostic=True,
        )

    request.session.clear()
    request.session[SESSION_USER_KEY] = user_id
    request.session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)
    return RedirectResponse("/", status_code=303)


@router.post(
    "/login",
    response_class=HTMLResponse,
    response_model=None,
    name="login_submit",
)
def login_submit(
    request: Request,
    email: Annotated[str, Form(max_length=320)],
    password: Annotated[str, Form(max_length=1024)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    next_url: Annotated[str, Form(max_length=2048)] = "/",
) -> HTMLResponse | RedirectResponse:
    del _csrf_valid
    mfa_challenge_token: str | None = None
    try:
        normalized_email = email.strip().casefold()
        client_host = request.client.host if request.client is not None else "unknown"
        bucket_hashes = login_bucket_hashes(normalized_email, client_host)
        with Session(get_engine()) as session:
            if is_login_throttled(session, bucket_hashes):
                return render_login(
                    request,
                    status_code=401,
                    error_message="メールアドレスまたはパスワードを確認してください。",
                    next_url=next_url,
                )
            user = session.scalar(
                select(User).where(
                    User.email == normalized_email,
                    User.is_active.is_(True),
                )
            )
            password_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH
            password_is_valid = verify_password(password, password_hash)
            if user is None or not password_is_valid:
                record_login_failure(session, bucket_hashes)
                record_audit_event(
                    session,
                    action="auth.login",
                    result="failure",
                    actor_id=user.id if user is not None else None,
                    target_type="user" if user is not None else None,
                    target_id=user.id if user is not None else None,
                )
                session.commit()
            elif user.role == "admin":
                validate_mfa_encryption_key()
                binding_hash = challenge_binding_hash(
                    client_host,
                    request.headers.get("user-agent", ""),
                )
                bucket_hashes = mfa_attempt_bucket_hashes(user.id, binding_hash)
                if is_mfa_throttled(session, bucket_hashes):
                    return render_login(
                        request,
                        status_code=429,
                        error_message="MFA確認を一時停止しています。時間をおいて再度ログインしてください。",
                        next_url=next_url,
                    )

                credential = session.get(UserMfaCredential, user.id)
                if credential is not None:
                    decrypt_totp_secret(credential.secret_ciphertext, user.id)
                now = datetime.now(timezone.utc)
                session.execute(
                    delete(MfaChallenge).where(
                        MfaChallenge.expires_at <= now
                    )
                )
                session.execute(
                    update(MfaChallenge)
                    .where(
                        MfaChallenge.user_id == user.id,
                        MfaChallenge.consumed_at.is_(None),
                    )
                    .values(consumed_at=now)
                    .execution_options(synchronize_session=False)
                )
                mfa_challenge_token, challenge_hash = new_challenge_token()
                session.add(
                    MfaChallenge(
                        challenge_hash=challenge_hash,
                        user_id=user.id,
                        purpose="login" if credential is not None else "enroll",
                        redirect_to=safe_redirect_target(next_url),
                        binding_hash=binding_hash,
                        expires_at=now + MFA_CHALLENGE_TTL,
                    )
                )
                session.commit()
            else:
                authenticated_user_id = user.id
                record_audit_event(
                    session,
                    action="auth.login",
                    result="success",
                    actor_id=authenticated_user_id,
                    target_type="user",
                    target_id=authenticated_user_id,
                )
                session.commit()
    except MfaConfigurationError:
        return render_login(
            request,
            status_code=503,
            error_message="MFAの暗号化設定を確認できません。管理者へ連絡してください。",
            next_url=next_url,
        )
    except SQLAlchemyError:
        logger.exception("Could not authenticate a login request")
        return render_login(
            request,
            status_code=503,
            error_message="ログインを確認できません。時間をおいて再度お試しください。",
            next_url=next_url,
        )

    if user is None or not password_is_valid:
        return render_login(
            request,
            status_code=401,
            error_message="メールアドレスまたはパスワードを確認してください。",
            next_url=next_url,
        )

    if mfa_challenge_token is not None:
        request.session.clear()
        request.session[MFA_CHALLENGE_SESSION_KEY] = mfa_challenge_token
        request.session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)
        return RedirectResponse("/mfa/verify", status_code=303)

    request.session.clear()
    request.session[SESSION_USER_KEY] = authenticated_user_id
    request.session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)
    return RedirectResponse(
        safe_redirect_target(next_url),
        status_code=303,
    )


@router.post("/logout", name="logout")
def logout(
    request: Request,
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
) -> RedirectResponse:
    del _csrf_valid
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
