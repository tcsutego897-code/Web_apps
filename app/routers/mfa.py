import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_engine
from app.models import (
    MfaChallenge,
    MfaRecoveryCode,
    User,
    UserMfaCredential,
)
from app.security import (
    CSRF_SESSION_KEY,
    SESSION_USER_KEY,
    SESSION_MFA_VERIFIED_KEY,
    get_csrf_token,
    require_authenticated_user,
    verify_csrf_token,
    verify_password,
)
from app.services.audit import record_audit_event
from app.services.mfa import (
    MFA_CHALLENGE_SESSION_KEY,
    MfaConfigurationError,
    build_totp_uri,
    challenge_binding_hash,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    matching_totp_step,
    mfa_attempt_bucket_hashes,
    new_challenge_token,
    recovery_code_hash,
    validate_mfa_encryption_key,
)
from app.services.mfa_throttle import (
    MFA_CHALLENGE_FAILURE_LIMIT,
    consume_challenge,
    expire_challenge,
    is_mfa_throttled,
    record_mfa_failure,
    reset_mfa_failures,
)
from app.web import templates

router = APIRouter()
logger = logging.getLogger(__name__)


def _client_binding(request: Request) -> str:
    client_host = request.client.host if request.client is not None else "unknown"
    user_agent = request.headers.get("user-agent", "")
    return challenge_binding_hash(client_host, user_agent)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _load_challenge(
    session: Session,
    request: Request,
) -> tuple[MfaChallenge, User] | None:
    token = request.session.get(MFA_CHALLENGE_SESSION_KEY)
    if not isinstance(token, str):
        return None
    challenge_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    challenge = session.get(MfaChallenge, challenge_hash)
    if challenge is None:
        return None

    now = datetime.now(timezone.utc)
    if _as_utc(challenge.expires_at) <= now:
        expire_challenge(session, challenge_hash, now=now)
        session.commit()
        return None
    if not hmac.compare_digest(challenge.binding_hash, _client_binding(request)):
        return None
    if (
        challenge.consumed_at is not None
        or challenge.failure_count >= MFA_CHALLENGE_FAILURE_LIMIT
    ):
        return None

    user = session.scalar(
        select(User).where(
            User.id == challenge.user_id,
            User.is_active.is_(True),
            User.role == "admin",
        )
    )
    if user is None:
        expire_challenge(session, challenge_hash, now=now)
        session.commit()
        return None

    credential = session.get(UserMfaCredential, user.id)
    if (challenge.purpose == "login" and credential is None) or (
        challenge.purpose == "enroll" and credential is not None
    ):
        expire_challenge(session, challenge_hash, now=now)
        session.commit()
        return None
    return challenge, user


def _render_verify(
    request: Request,
    *,
    purpose: str,
    user_email: str,
    status_code: int = 200,
    error_message: str | None = None,
    secret: str | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="pages/mfa_verify.html",
        context={
            "app_name": get_settings().app_name,
            "csrf_token": get_csrf_token(request),
            "current_user": None,
            "error_message": error_message,
            "purpose": purpose,
            "user_email": user_email,
            "totp_secret": secret,
            "totp_uri": (
                build_totp_uri(secret, user_email, get_settings().app_name)
                if secret is not None
                else None
            ),
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _render_recovery_codes(
    request: Request,
    *,
    codes: tuple[str, ...] = (),
    error_message: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="pages/mfa_recovery_codes.html",
        context={
            "app_name": get_settings().app_name,
            "csrf_token": get_csrf_token(request),
            "current_user": getattr(request.state, "current_user", None),
            "recovery_codes": codes,
            "error_message": error_message,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _login_redirect(request: Request, *, expired: bool = True) -> RedirectResponse:
    request.session.clear()
    suffix = "?mfa_expired=1" if expired else ""
    return RedirectResponse(f"/login{suffix}", status_code=303)


def _establish_login_session(request: Request, user_id: int) -> None:
    request.session.clear()
    request.session[SESSION_USER_KEY] = user_id
    request.session[SESSION_MFA_VERIFIED_KEY] = True
    request.session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)


def _complete_login(
    request: Request,
    *,
    user_id: int,
    redirect_to: str,
) -> RedirectResponse:
    _establish_login_session(request, user_id)
    return RedirectResponse(redirect_to, status_code=303)


def _record_failed_factor(
    session: Session,
    *,
    challenge: MfaChallenge | None,
    user: User,
    bucket_hashes: tuple[str, str],
) -> None:
    record_mfa_failure(
        session,
        bucket_hashes,
        challenge.challenge_hash if challenge is not None else None,
    )
    record_audit_event(
        session,
        action="auth.mfa",
        result="failure",
        actor_id=user.id,
        target_type="user",
        target_id=user.id,
    )


@router.get("/mfa/verify", response_class=HTMLResponse, name="mfa_verify")
def verify_mfa_page(request: Request) -> Response:
    try:
        with Session(get_engine()) as session:
            challenge_state = _load_challenge(session, request)
            if challenge_state is None:
                return _login_redirect(request)
            challenge, user = challenge_state
            bucket_hashes = mfa_attempt_bucket_hashes(
                user.id,
                challenge.binding_hash,
            )
            if is_mfa_throttled(session, bucket_hashes):
                return _render_verify(
                    request,
                    purpose=challenge.purpose,
                    user_email=user.email,
                    status_code=429,
                    error_message="確認を一時停止しています。時間をおいて再度ログインしてください。",
                )
            secret = None
            if challenge.pending_secret_ciphertext is not None:
                secret = decrypt_totp_secret(
                    challenge.pending_secret_ciphertext,
                    user.id,
                )
            return _render_verify(
                request,
                purpose=challenge.purpose,
                user_email=user.email,
                secret=secret,
            )
    except MfaConfigurationError:
        return _render_verify(
            request,
            purpose="login",
            user_email="",
            status_code=503,
            error_message="MFAの暗号化設定を確認できません。管理者へ連絡してください。",
        )
    except SQLAlchemyError:
        logger.exception("Could not load an MFA challenge")
        return _render_verify(
            request,
            purpose="login",
            user_email="",
            status_code=503,
            error_message="MFA確認を処理できません。時間をおいて再度お試しください。",
        )


@router.post(
    "/mfa/setup",
    response_class=HTMLResponse,
    response_model=None,
    name="mfa_setup",
)
def setup_mfa(
    request: Request,
    current_password: Annotated[str, Form(max_length=1024)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
) -> Response:
    del _csrf_valid
    try:
        with Session(get_engine()) as session:
            challenge_state = _load_challenge(session, request)
            if challenge_state is None:
                return _login_redirect(request)
            challenge, user = challenge_state
            if challenge.purpose != "enroll":
                return _login_redirect(request, expired=False)
            bucket_hashes = mfa_attempt_bucket_hashes(
                user.id,
                challenge.binding_hash,
            )
            if is_mfa_throttled(session, bucket_hashes):
                return _render_verify(
                    request,
                    purpose=challenge.purpose,
                    user_email=user.email,
                    status_code=429,
                    error_message="確認を一時停止しています。時間をおいて再度ログインしてください。",
                )
            if not verify_password(current_password, user.password_hash):
                failed_count = challenge.failure_count + 1
                _record_failed_factor(
                    session,
                    challenge=challenge,
                    user=user,
                    bucket_hashes=bucket_hashes,
                )
                session.commit()
                if failed_count >= MFA_CHALLENGE_FAILURE_LIMIT:
                    return _login_redirect(request)
                return _render_verify(
                    request,
                    purpose=challenge.purpose,
                    user_email=user.email,
                    status_code=401,
                    error_message="パスワードを確認できませんでした。",
                )

            validate_mfa_encryption_key()
            ciphertext = challenge.pending_secret_ciphertext
            if ciphertext is None:
                secret = generate_totp_secret()
                proposed_ciphertext = encrypt_totp_secret(secret, user.id)
                result = session.execute(
                    update(MfaChallenge)
                    .where(
                        MfaChallenge.challenge_hash == challenge.challenge_hash,
                        MfaChallenge.consumed_at.is_(None),
                        MfaChallenge.expires_at > datetime.now(timezone.utc),
                        MfaChallenge.pending_secret_ciphertext.is_(None),
                    )
                    .values(pending_secret_ciphertext=proposed_ciphertext)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount == 1:
                    ciphertext = proposed_ciphertext
                else:
                    session.refresh(challenge)
                    ciphertext = challenge.pending_secret_ciphertext
            if ciphertext is None:
                session.rollback()
                return _login_redirect(request)
            session.commit()
            secret = decrypt_totp_secret(ciphertext, user.id)
            return _render_verify(
                request,
                purpose=challenge.purpose,
                user_email=user.email,
                secret=secret,
            )
    except MfaConfigurationError:
        return _render_verify(
            request,
            purpose="enroll",
            user_email="",
            status_code=503,
            error_message="MFAの暗号化設定を確認できません。管理者へ連絡してください。",
        )
    except SQLAlchemyError:
        logger.exception("Could not start MFA enrollment")
        return _render_verify(
            request,
            purpose="enroll",
            user_email="",
            status_code=503,
            error_message="MFA設定を開始できません。時間をおいて再度お試しください。",
        )


@router.post(
    "/mfa/verify",
    response_class=HTMLResponse,
    response_model=None,
    name="mfa_verify_submit",
)
def verify_mfa_submit(
    request: Request,
    code: Annotated[str, Form(max_length=128)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    current_password: Annotated[str, Form(max_length=1024)] = "",
) -> Response:
    del _csrf_valid
    try:
        with Session(get_engine()) as session:
            challenge_state = _load_challenge(session, request)
            if challenge_state is None:
                return _login_redirect(request)
            challenge, user = challenge_state
            bucket_hashes = mfa_attempt_bucket_hashes(
                user.id,
                challenge.binding_hash,
            )
            if is_mfa_throttled(session, bucket_hashes):
                return _render_verify(
                    request,
                    purpose=challenge.purpose,
                    user_email=user.email,
                    status_code=429,
                    error_message="確認を一時停止しています。時間をおいて再度ログインしてください。",
                )

            if challenge.purpose == "enroll":
                valid_password = verify_password(current_password, user.password_hash)
                encrypted_secret = challenge.pending_secret_ciphertext
                secret = (
                    decrypt_totp_secret(encrypted_secret, user.id)
                    if encrypted_secret is not None
                    else None
                )
                accepted_step = (
                    matching_totp_step(secret, code, last_accepted_step=None)
                    if secret is not None
                    else None
                )
                if not valid_password or accepted_step is None or secret is None:
                    failed_count = challenge.failure_count + 1
                    _record_failed_factor(
                        session,
                        challenge=challenge,
                        user=user,
                        bucket_hashes=bucket_hashes,
                    )
                    record_audit_event(
                        session,
                        action="mfa.enrollment",
                        result="failure",
                        actor_id=user.id,
                        target_type="user",
                        target_id=user.id,
                    )
                    session.commit()
                    if failed_count >= MFA_CHALLENGE_FAILURE_LIMIT:
                        return _login_redirect(request)
                    return _render_verify(
                        request,
                        purpose=challenge.purpose,
                        user_email=user.email,
                        status_code=401,
                        secret=secret,
                        error_message="パスワードまたは確認コードを確認してください。",
                    )

                if not consume_challenge(session, challenge.challenge_hash):
                    session.rollback()
                    return _login_redirect(request)
                session.add(
                    UserMfaCredential(
                        user_id=user.id,
                        secret_ciphertext=encrypted_secret,
                        last_accepted_step=accepted_step,
                    )
                )
                recovery_codes = generate_recovery_codes()
                session.add_all(
                    [
                        MfaRecoveryCode(
                            user_id=user.id,
                            code_hash=recovery_code_hash(recovery_code),
                        )
                        for recovery_code in recovery_codes
                    ]
                )
                reset_mfa_failures(session, bucket_hashes)
                record_audit_event(
                    session,
                    action="mfa.enabled",
                    result="success",
                    actor_id=user.id,
                    target_type="user",
                    target_id=user.id,
                )
                record_audit_event(
                    session,
                    action="auth.login",
                    result="success",
                    actor_id=user.id,
                    target_type="user",
                    target_id=user.id,
                )
                session.commit()
                _establish_login_session(request, user.id)
                request.state.current_user = user
                response = _render_recovery_codes(
                    request,
                    codes=recovery_codes,
                )
                return response

            credential = session.get(UserMfaCredential, user.id)
            if credential is None:
                session.rollback()
                return _login_redirect(request)
            secret = decrypt_totp_secret(credential.secret_ciphertext, user.id)
            accepted_step = matching_totp_step(
                secret,
                code,
                last_accepted_step=credential.last_accepted_step,
            )
            accepted = False
            factor = "totp"
            if accepted_step is not None:
                result = session.execute(
                    update(UserMfaCredential)
                    .where(
                        UserMfaCredential.user_id == user.id,
                        UserMfaCredential.last_accepted_step < accepted_step,
                    )
                    .values(last_accepted_step=accepted_step)
                )
                accepted = result.rowcount == 1
            else:
                code_hash = recovery_code_hash(code)
                if code_hash:
                    result = session.execute(
                        update(MfaRecoveryCode)
                        .where(
                            MfaRecoveryCode.user_id == user.id,
                            MfaRecoveryCode.code_hash == code_hash,
                            MfaRecoveryCode.used_at.is_(None),
                        )
                        .values(used_at=datetime.now(timezone.utc))
                    )
                    accepted = result.rowcount == 1
                    factor = "recovery_code"

            if not accepted:
                failed_count = challenge.failure_count + 1
                _record_failed_factor(
                    session,
                    challenge=challenge,
                    user=user,
                    bucket_hashes=bucket_hashes,
                )
                session.commit()
                if failed_count >= MFA_CHALLENGE_FAILURE_LIMIT:
                    return _login_redirect(request)
                return _render_verify(
                    request,
                    purpose=challenge.purpose,
                    user_email=user.email,
                    status_code=401,
                    error_message="確認コードを確認してください。",
                )

            if not consume_challenge(session, challenge.challenge_hash):
                session.rollback()
                return _login_redirect(request)
            reset_mfa_failures(session, bucket_hashes)
            record_audit_event(
                session,
                action="auth.mfa",
                result=factor,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
            )
            record_audit_event(
                session,
                action="auth.login",
                result="success",
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
            )
            user_id = user.id
            redirect_to = challenge.redirect_to
            session.commit()
        return _complete_login(
            request,
            user_id=user_id,
            redirect_to=redirect_to,
        )
    except MfaConfigurationError:
        return _render_verify(
            request,
            purpose="login",
            user_email="",
            status_code=503,
            error_message="MFAの暗号化設定を確認できません。管理者へ連絡してください。",
        )
    except SQLAlchemyError:
        logger.exception("Could not verify an MFA challenge")
        return _render_verify(
            request,
            purpose="login",
            user_email="",
            status_code=503,
            error_message="MFA確認を処理できません。時間をおいて再度お試しください。",
        )


@router.post(
    "/account/mfa/recovery-codes",
    response_class=HTMLResponse,
    response_model=None,
    name="mfa_recovery_codes",
)
def regenerate_recovery_codes(
    request: Request,
    current_password: Annotated[str, Form(max_length=1024)],
    code: Annotated[str, Form(max_length=128)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    current_user: User = Depends(require_authenticated_user),
) -> Response:
    del _csrf_valid
    if current_user.role != "admin":
        return _render_recovery_codes(
            request,
            error_message="この操作を実行する権限がありません。",
            status_code=403,
        )
    try:
        with Session(get_engine()) as session:
            user = session.scalar(
                select(User).where(
                    User.id == current_user.id,
                    User.is_active.is_(True),
                    User.role == "admin",
                )
            )
            credential = session.get(UserMfaCredential, current_user.id)
            if user is None or credential is None:
                return _render_recovery_codes(
                    request,
                    error_message="MFA状態を確認できません。",
                    status_code=503,
                )

            binding_hash = _client_binding(request)
            bucket_hashes = mfa_attempt_bucket_hashes(user.id, binding_hash)
            if is_mfa_throttled(session, bucket_hashes):
                return _render_recovery_codes(
                    request,
                    error_message="確認を一時停止しています。時間をおいて再度お試しください。",
                    status_code=429,
                )

            secret = decrypt_totp_secret(credential.secret_ciphertext, user.id)
            accepted_step = matching_totp_step(
                secret,
                code,
                last_accepted_step=credential.last_accepted_step,
            )
            if (
                not verify_password(current_password, user.password_hash)
                or accepted_step is None
            ):
                record_mfa_failure(session, bucket_hashes, None)
                record_audit_event(
                    session,
                    action="mfa.recovery_codes",
                    result="failure",
                    actor_id=user.id,
                    target_type="user",
                    target_id=user.id,
                )
                session.commit()
                return _render_recovery_codes(
                    request,
                    error_message="パスワードまたは確認コードを確認してください。",
                    status_code=401,
                )

            result = session.execute(
                update(UserMfaCredential)
                .where(
                    UserMfaCredential.user_id == user.id,
                    UserMfaCredential.last_accepted_step < accepted_step,
                )
                .values(last_accepted_step=accepted_step)
            )
            if result.rowcount != 1:
                session.rollback()
                return _render_recovery_codes(
                    request,
                    error_message="確認コードを再利用できません。新しいコードを入力してください。",
                    status_code=401,
                )

            recovery_codes = generate_recovery_codes()
            session.execute(
                delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id)
            )
            session.add_all(
                [
                    MfaRecoveryCode(
                        user_id=user.id,
                        code_hash=recovery_code_hash(recovery_code),
                    )
                    for recovery_code in recovery_codes
                ]
            )
            reset_mfa_failures(session, bucket_hashes)
            record_audit_event(
                session,
                action="mfa.recovery_codes",
                result="regenerated",
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
            )
            session.commit()
            return _render_recovery_codes(
                request,
                codes=recovery_codes,
            )
    except MfaConfigurationError:
        return _render_recovery_codes(
            request,
            error_message="MFAの暗号化設定を確認できません。管理者へ連絡してください。",
            status_code=503,
        )
    except SQLAlchemyError:
        logger.exception("Could not regenerate MFA recovery codes")
        return _render_recovery_codes(
            request,
            error_message="リカバリーコードを再発行できません。時間をおいて再度お試しください。",
            status_code=503,
        )
