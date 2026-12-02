from sqlalchemy.orm import Session

from app.models import AuditEvent


def record_audit_event(
    session: Session,
    *,
    action: str,
    result: str,
    actor_id: int | None = None,
    target_type: str | None = None,
    target_id: int | None = None,
    related_target_type: str | None = None,
    related_target_id: int | None = None,
) -> None:
    session.add(
        AuditEvent(
            actor_id=actor_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            related_target_type=related_target_type,
            related_target_id=related_target_id,
            result=result,
        )
    )
