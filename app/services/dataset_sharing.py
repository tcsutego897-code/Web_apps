from sqlalchemy import or_, select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.orm import Session, aliased

from app.models import Dataset, DatasetShare, User
from app.services.audit import record_audit_event


def accessible_dataset_filter(user_id: int) -> ColumnElement[bool]:
    shared_dataset = aliased(Dataset)
    owner = aliased(User)
    recipient = aliased(User)
    shared_dataset_ids = (
        select(DatasetShare.dataset_id)
        .join(shared_dataset, shared_dataset.id == DatasetShare.dataset_id)
        .join(owner, owner.id == shared_dataset.owner_id)
        .join(recipient, recipient.id == DatasetShare.recipient_id)
        .where(
            DatasetShare.recipient_id == user_id,
            owner.is_active.is_(True),
            recipient.is_active.is_(True),
        )
    )
    return or_(
        Dataset.owner_id == user_id,
        Dataset.id.in_(shared_dataset_ids),
    )


def record_share_revoked(
    session: Session,
    *,
    share: DatasetShare,
    actor_id: int | None,
) -> None:
    record_audit_event(
        session,
        action="dataset.share_revoked",
        result="success",
        actor_id=actor_id,
        target_type="dataset",
        target_id=share.dataset_id,
        related_target_type="user",
        related_target_id=share.recipient_id,
    )
    session.delete(share)


def revoke_shares_for_dataset(
    session: Session,
    *,
    dataset_id: int,
    actor_id: int | None,
) -> None:
    shares = session.scalars(
        select(DatasetShare).where(DatasetShare.dataset_id == dataset_id)
    ).all()
    for share in shares:
        record_share_revoked(session, share=share, actor_id=actor_id)


def revoke_shares_for_user(
    session: Session,
    *,
    user_id: int,
    actor_id: int | None,
) -> None:
    shares = session.scalars(
        select(DatasetShare)
        .join(Dataset, Dataset.id == DatasetShare.dataset_id)
        .where(
            or_(
                DatasetShare.recipient_id == user_id,
                Dataset.owner_id == user_id,
            )
        )
    ).all()
    for share in shares:
        record_share_revoked(session, share=share, actor_id=actor_id)
