import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_engine
from app.models import Dataset, DatasetShare, User
from app.security import (
    get_csrf_token,
    require_authenticated_user,
    verify_csrf_token,
)
from app.services.audit import record_audit_event
from app.services.dataset_sharing import record_share_revoked
from app.web import templates

router = APIRouter()
logger = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _owned_dataset(
    session: Session,
    *,
    dataset_id: int,
    owner_id: int,
    lock: bool = False,
) -> Dataset:
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == owner_id,
    )
    if lock:
        statement = statement.with_for_update()
    dataset = session.scalar(statement)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return dataset


def _load_share_rows(session: Session, dataset_id: int) -> list[dict[str, object]]:
    return [
        {
            "id": share.id,
            "email": email,
            "created_at": share.created_at,
        }
        for share, email in session.execute(
            select(DatasetShare, User.email)
            .join(User, User.id == DatasetShare.recipient_id)
            .where(DatasetShare.dataset_id == dataset_id)
            .order_by(DatasetShare.created_at, DatasetShare.id)
        )
    ]


def _render_share_manager(
    request: Request,
    *,
    dataset: Dataset,
    share_rows: list[dict[str, object]],
    status_code: int = 200,
    error_message: str | None = None,
    email_address: str = "",
    shared: bool = False,
    revoked: bool = False,
    conflict: bool = False,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="pages/dataset_shares.html",
        context={
            "app_name": get_settings().app_name,
            "csrf_token": get_csrf_token(request),
            "current_user": getattr(request.state, "current_user", None),
            "dataset": dataset,
            "share_rows": share_rows,
            "error_message": error_message,
            "email_address": email_address,
            "shared": shared,
            "revoked": revoked,
            "conflict": conflict,
        },
        status_code=status_code,
    )


@router.get(
    "/datasets/{dataset_id}/shares",
    response_class=HTMLResponse,
    name="dataset_shares",
)
def dataset_shares_page(
    request: Request,
    dataset_id: int,
    current_user: User = Depends(require_authenticated_user),
    shared: bool = False,
    revoked: bool = False,
    conflict: bool = False,
) -> HTMLResponse:
    try:
        with Session(get_engine()) as session:
            dataset = _owned_dataset(
                session,
                dataset_id=dataset_id,
                owner_id=current_user.id,
            )
            share_rows = _load_share_rows(session, dataset.id)
    except HTTPException:
        raise
    except SQLAlchemyError:
        logger.exception("Could not load shares for dataset %s", dataset_id)
        raise HTTPException(status_code=503, detail="共有設定を読み込めませんでした。")

    return _render_share_manager(
        request,
        dataset=dataset,
        share_rows=share_rows,
        shared=shared,
        revoked=revoked,
        conflict=conflict,
    )


@router.post(
    "/datasets/{dataset_id}/shares/preview",
    response_class=HTMLResponse,
    name="dataset_share_preview",
)
def preview_dataset_share(
    request: Request,
    dataset_id: int,
    recipient_email: Annotated[str, Form(max_length=320)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    current_user: User = Depends(require_authenticated_user),
) -> HTMLResponse:
    del _csrf_valid
    normalized_email = recipient_email.strip().casefold()
    try:
        with Session(get_engine()) as session:
            dataset = _owned_dataset(
                session,
                dataset_id=dataset_id,
                owner_id=current_user.id,
            )
            share_rows = _load_share_rows(session, dataset.id)
            if not EMAIL_PATTERN.fullmatch(normalized_email):
                return _render_share_manager(
                    request,
                    dataset=dataset,
                    share_rows=share_rows,
                    status_code=400,
                    error_message="有効なメールアドレスを入力してください。",
                    email_address=recipient_email,
                )
            recipient = session.scalar(
                select(User).where(
                    User.email == normalized_email,
                    User.is_active.is_(True),
                )
            )
            if recipient is None:
                return _render_share_manager(
                    request,
                    dataset=dataset,
                    share_rows=share_rows,
                    status_code=400,
                    error_message="有効な登録済み利用者が見つかりません。",
                    email_address=recipient_email,
                )
            if recipient.id == current_user.id:
                return _render_share_manager(
                    request,
                    dataset=dataset,
                    share_rows=share_rows,
                    status_code=400,
                    error_message="自分自身には共有できません。",
                    email_address=recipient_email,
                )
            if session.scalar(
                select(DatasetShare.id).where(
                    DatasetShare.dataset_id == dataset.id,
                    DatasetShare.recipient_id == recipient.id,
                )
            ) is not None:
                return _render_share_manager(
                    request,
                    dataset=dataset,
                    share_rows=share_rows,
                    status_code=409,
                    error_message="この利用者には既に共有されています。",
                    email_address=recipient_email,
                )

            return templates.TemplateResponse(
                request=request,
                name="pages/dataset_share_confirm.html",
                context={
                    "app_name": get_settings().app_name,
                    "csrf_token": get_csrf_token(request),
                    "current_user": getattr(request.state, "current_user", None),
                    "dataset": dataset,
                    "recipient": recipient,
                    "error_message": None,
                },
            )
    except HTTPException:
        raise
    except SQLAlchemyError:
        logger.exception("Could not preview share for dataset %s", dataset_id)
        raise HTTPException(status_code=503, detail="共有内容を確認できませんでした。")


@router.post(
    "/datasets/{dataset_id}/shares",
    response_class=HTMLResponse,
    response_model=None,
    name="dataset_share_create",
)
def create_dataset_share(
    dataset_id: int,
    recipient_id: Annotated[int, Form()],
    recipient_email: Annotated[str, Form(max_length=320)],
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    current_user: User = Depends(require_authenticated_user),
    confirm_share: Annotated[str | None, Form()] = None,
) -> HTMLResponse | RedirectResponse:
    del _csrf_valid
    if confirm_share != "yes":
        raise HTTPException(status_code=400, detail="共有の確認が必要です。")

    try:
        with Session(get_engine()) as session:
            _owned_dataset(
                session,
                dataset_id=dataset_id,
                owner_id=current_user.id,
            )
            locked_users = session.scalars(
                select(User)
                .where(
                    User.id.in_((current_user.id, recipient_id)),
                    User.is_active.is_(True),
                )
                .order_by(User.id)
                .with_for_update()
            ).all()
            users_by_id = {user.id: user for user in locked_users}
            actor = users_by_id.get(current_user.id)
            recipient = users_by_id.get(recipient_id)
            if (
                actor is None
                or recipient is None
                or recipient.id == current_user.id
                or recipient.email != recipient_email.strip().casefold()
            ):
                raise HTTPException(
                    status_code=409,
                    detail="共有先の情報が変わりました。共有内容を再確認してください。",
                )
            dataset = _owned_dataset(
                session,
                dataset_id=dataset_id,
                owner_id=current_user.id,
                lock=True,
            )
            if session.scalar(
                select(DatasetShare.id).where(
                    DatasetShare.dataset_id == dataset.id,
                    DatasetShare.recipient_id == recipient.id,
                )
            ) is not None:
                raise HTTPException(status_code=409, detail="既に共有されています。")

            share = DatasetShare(
                dataset_id=dataset.id,
                recipient_id=recipient.id,
            )
            session.add(share)
            record_audit_event(
                session,
                action="dataset.shared",
                result="success",
                actor_id=current_user.id,
                target_type="dataset",
                target_id=dataset.id,
                related_target_type="user",
                related_target_id=recipient.id,
            )
            session.commit()
    except HTTPException:
        raise
    except IntegrityError:
        logger.info("Share was concurrently added for dataset %s", dataset_id)
        return RedirectResponse(
            f"/datasets/{dataset_id}/shares?conflict=1",
            status_code=303,
        )
    except SQLAlchemyError:
        logger.exception("Could not share dataset %s", dataset_id)
        raise HTTPException(status_code=503, detail="共有を保存できませんでした。")

    return RedirectResponse(
        f"/datasets/{dataset_id}/shares?shared=1",
        status_code=303,
    )


@router.post(
    "/datasets/{dataset_id}/shares/{share_id}/revoke",
    response_class=HTMLResponse,
    name="dataset_share_revoke",
)
def revoke_dataset_share(
    dataset_id: int,
    share_id: int,
    _csrf_valid: Annotated[None, Depends(verify_csrf_token)],
    current_user: User = Depends(require_authenticated_user),
    confirm_revoke: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    del _csrf_valid
    if confirm_revoke != "yes":
        raise HTTPException(status_code=400, detail="共有解除の確認が必要です。")
    try:
        with Session(get_engine()) as session:
            _owned_dataset(
                session,
                dataset_id=dataset_id,
                owner_id=current_user.id,
                lock=True,
            )
            share = session.scalar(
                select(DatasetShare).where(
                    DatasetShare.id == share_id,
                    DatasetShare.dataset_id == dataset_id,
                )
            )
            if share is None:
                raise HTTPException(status_code=404, detail="Share not found")
            record_share_revoked(session, share=share, actor_id=current_user.id)
            session.commit()
    except HTTPException:
        raise
    except SQLAlchemyError:
        logger.exception("Could not revoke share %s", share_id)
        raise HTTPException(status_code=503, detail="共有を解除できませんでした。")

    return RedirectResponse(
        f"/datasets/{dataset_id}/shares?revoked=1",
        status_code=303,
    )
