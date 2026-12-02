import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from sqlite3 import Connection
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import Base
from app.main import app
from app.models import AuditEvent, Dataset, DatasetField, DatasetShare, Record, User
from tests.security_helpers import TEST_EMAIL, add_user, sign_in

RECIPIENT_EMAIL = "recipient@example.test"
STRANGER_EMAIL = "stranger@example.test"
OWNER_RECORD = "private-record-value-91d2"


@pytest.fixture
def sharing_database(
    tmp_path: Path,
) -> Iterator[tuple[Engine, int, int, int, int]]:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'sharing.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: Connection, _record: object) -> None:
        del _record
        connection.execute("PRAGMA foreign_keys = ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        owner = add_user(session)
        recipient = add_user(session, email=RECIPIENT_EMAIL, role="viewer")
        stranger = add_user(session, email=STRANGER_EMAIL, role="viewer")
        owner_dataset = Dataset(
            owner_id=owner.id,
            name="Owner private dataset",
            source_filename="private.xlsx",
            sheet_name="Records",
            record_count=1,
            fields=[
                DatasetField(
                    key="field_1",
                    source_name="Private",
                    display_name="Private",
                    position=0,
                )
            ],
            records=[
                Record(
                    source_row_number=2,
                    data={"field_1": OWNER_RECORD},
                )
            ],
        )
        other_dataset = Dataset(
            owner_id=stranger.id,
            name="Stranger private dataset",
            source_filename="stranger.xlsx",
            sheet_name="Records",
            record_count=0,
        )
        session.add_all([owner_dataset, other_dataset])
        session.commit()
        owner_dataset_id = owner_dataset.id
        other_dataset_id = other_dataset.id
        recipient_id = recipient.id
        owner_id = owner.id

    yield engine, owner_id, recipient_id, owner_dataset_id, other_dataset_id
    engine.dispose()


async def _request(
    path: str,
    *,
    email: str = TEST_EMAIL,
    method: str = "GET",
    data: dict[str, str] | None = None,
    csrf_path: str = "/",
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        await sign_in(client, email=email)
        if method == "GET":
            return await client.get(path)
        csrf_page = await client.get(csrf_path)
        token_match = re.search(
            r'name="csrf_token" value="([^"]+)"',
            csrf_page.text,
        )
        assert token_match is not None
        post_data = dict(data or {})
        post_data["csrf_token"] = token_match.group(1)
        return await client.post(path, data=post_data)


def request(path: str, **kwargs: object) -> httpx.Response:
    return asyncio.run(_request(path, **kwargs))


async def _create_share(dataset_id: int) -> tuple[httpx.Response, httpx.Response]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        await sign_in(client)
        manager = await client.get(f"/datasets/{dataset_id}/shares")
        csrf_match = re.search(
            r'name="csrf_token" value="([^"]+)"',
            manager.text,
        )
        assert csrf_match is not None
        preview = await client.post(
            f"/datasets/{dataset_id}/shares/preview",
            data={
                "csrf_token": csrf_match.group(1),
                "recipient_email": RECIPIENT_EMAIL,
            },
        )
        assert RECIPIENT_EMAIL in preview.text
        recipient_id_match = re.search(
            r'name="recipient_id" value="(\d+)"',
            preview.text,
        )
        preview_csrf_match = re.search(
            r'name="csrf_token" value="([^"]+)"',
            preview.text,
        )
        assert recipient_id_match is not None
        assert preview_csrf_match is not None
        confirmation = await client.post(
            f"/datasets/{dataset_id}/shares",
            data={
                "csrf_token": preview_csrf_match.group(1),
                "recipient_id": recipient_id_match.group(1),
                "recipient_email": RECIPIENT_EMAIL,
                "confirm_share": "yes",
            },
        )
        return preview, confirmation


@pytest.fixture
def patched_app_engines(sharing_database: tuple[Engine, int, int, int, int]):
    engine = sharing_database[0]
    with (
        patch("app.routers.auth.get_engine", return_value=engine),
        patch("app.routers.mfa.get_engine", return_value=engine),
        patch("app.routers.pages.get_engine", return_value=engine),
        patch("app.routers.shares.get_engine", return_value=engine),
        patch("app.routers.admin.get_engine", return_value=engine),
        patch("app.security.get_engine", return_value=engine),
    ):
        yield


def test_share_grants_only_confirmed_read_access_and_revoke_is_immediate(
    sharing_database: tuple[Engine, int, int, int, int],
    patched_app_engines: None,
) -> None:
    engine, _owner_id, _recipient_id, dataset_id, other_dataset_id = sharing_database
    before_share = request("/", email=RECIPIENT_EMAIL)
    assert before_share.status_code == 200
    assert "Owner private dataset" not in before_share.text

    preview, created = asyncio.run(_create_share(dataset_id))
    assert preview.status_code == 200
    assert "閲覧共有することを確認しました" in preview.text
    assert created.status_code == 303

    recipient_list = request("/", email=RECIPIENT_EMAIL)
    search_results = request(
        f"/search?dataset_id={dataset_id}",
        email=RECIPIENT_EMAIL,
    )
    with Session(engine) as session:
        record_id = session.scalar(
            select(Record.id).where(Record.dataset_id == dataset_id)
        )
    assert record_id is not None
    detail = request(
        f"/datasets/{dataset_id}/records/{record_id}",
        email=RECIPIENT_EMAIL,
    )
    assert recipient_list.status_code == 200
    assert "Owner private dataset" in recipient_list.text
    assert "共有・閲覧のみ" in recipient_list.text
    assert f"/datasets/{dataset_id}/manage" not in recipient_list.text
    assert "Stranger private dataset" not in recipient_list.text
    assert search_results.status_code == 200
    assert OWNER_RECORD in search_results.text
    assert detail.status_code == 200
    assert OWNER_RECORD in detail.text

    forbidden_management = request(
        f"/datasets/{dataset_id}/manage",
        email=RECIPIENT_EMAIL,
    )
    forbidden_shares = request(
        f"/datasets/{dataset_id}/shares",
        email=RECIPIENT_EMAIL,
    )
    forbidden_other_dataset = request(
        f"/search?dataset_id={other_dataset_id}",
        email=RECIPIENT_EMAIL,
    )
    assert forbidden_management.status_code == 404
    assert forbidden_shares.status_code == 404
    assert forbidden_other_dataset.status_code == 404
    assert OWNER_RECORD not in forbidden_other_dataset.text

    manager = request(f"/datasets/{dataset_id}/shares")
    share_action_match = re.search(
        rf'action="http://testserver/datasets/{dataset_id}/shares/(\d+)/revoke"',
        manager.text,
    )
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', manager.text)
    assert share_action_match is not None
    assert csrf_match is not None
    revoked = request(
        share_action_match.group(0).split('"', 2)[1],
        method="POST",
        data={"confirm_revoke": "yes"},
        csrf_path=f"/datasets/{dataset_id}/shares",
    )
    assert revoked.status_code == 303

    denied_list = request("/", email=RECIPIENT_EMAIL)
    denied_search = request(
        f"/search?dataset_id={dataset_id}",
        email=RECIPIENT_EMAIL,
    )
    denied_detail = request(
        f"/datasets/{dataset_id}/records/{record_id}",
        email=RECIPIENT_EMAIL,
    )
    assert "Owner private dataset" not in denied_list.text
    assert OWNER_RECORD not in denied_search.text
    assert denied_detail.status_code == 404
    with Session(engine) as session:
        assert session.scalar(
            select(DatasetShare.id).where(DatasetShare.dataset_id == dataset_id)
        ) is None
        share_events = session.scalars(
            select(AuditEvent).where(
                AuditEvent.action.in_(("dataset.shared", "dataset.share_revoked"))
            )
        ).all()
        assert len(share_events) == 2
        assert all(event.target_id == dataset_id for event in share_events)
        assert all(event.related_target_id == _recipient_id for event in share_events)


def test_share_requires_an_active_registered_recipient(
    sharing_database: tuple[Engine, int, int, int, int],
    patched_app_engines: None,
) -> None:
    _engine, _owner_id, _recipient_id, dataset_id, _other_dataset_id = sharing_database
    missing = request(
        f"/datasets/{dataset_id}/shares/preview",
        method="POST",
        csrf_path=f"/datasets/{dataset_id}/shares",
        data={"recipient_email": "unknown@example.test"},
    )
    assert missing.status_code == 400
    assert "有効な登録済み利用者が見つかりません" in missing.text


def test_share_is_not_committed_when_audit_recording_fails(
    sharing_database: tuple[Engine, int, int, int, int],
    patched_app_engines: None,
) -> None:
    engine, _owner_id, _recipient_id, dataset_id, _other_dataset_id = sharing_database
    with patch(
        "app.routers.shares.record_audit_event",
        side_effect=SQLAlchemyError("audit failure"),
    ):
        _preview, response = asyncio.run(_create_share(dataset_id))

    assert response.status_code == 503
    with Session(engine) as session:
        assert session.scalar(
            select(DatasetShare.id).where(DatasetShare.dataset_id == dataset_id)
        ) is None


def test_account_deactivation_revokes_shares_without_reactivation_restore(
    sharing_database: tuple[Engine, int, int, int, int],
    patched_app_engines: None,
) -> None:
    engine, owner_id, recipient_id, dataset_id, _other_dataset_id = sharing_database
    with Session(engine) as session:
        owner = session.get(User, owner_id)
        recipient = session.get(User, recipient_id)
        assert owner is not None
        assert recipient is not None
        outgoing_owner = add_user(
            session,
            email="outgoing-owner@example.test",
            role="viewer",
        )
        outgoing_owner_id = outgoing_owner.id
        outgoing_recipient = add_user(
            session,
            email="outgoing-recipient@example.test",
            role="viewer",
        )
        outgoing_recipient_id = outgoing_recipient.id
        other_dataset = Dataset(
            owner_id=outgoing_owner_id,
            name="Recipient-owned data",
            source_filename="recipient.xlsx",
            sheet_name="Records",
            record_count=0,
        )
        session.add(other_dataset)
        session.flush()
        recipient_owned_dataset_id = other_dataset.id
        session.add_all(
            [
                DatasetShare(dataset_id=dataset_id, recipient_id=recipient.id),
                DatasetShare(
                    dataset_id=recipient_owned_dataset_id,
                    recipient_id=outgoing_recipient_id,
                ),
            ]
        )
        admin = add_user(session, email="security-admin@example.test", role="admin")
        admin_id = admin.id
        session.commit()

    recipient_deactivated = request(
        f"/admin/users/{recipient_id}/active",
        email="security-admin@example.test",
        method="POST",
        csrf_path="/admin/users",
        data={"action": "deactivate"},
    )
    owner_deactivated = request(
        f"/admin/users/{outgoing_owner_id}/active",
        email="security-admin@example.test",
        method="POST",
        csrf_path="/admin/users",
        data={"action": "deactivate"},
    )
    reactivated = request(
        f"/admin/users/{recipient_id}/active",
        email="security-admin@example.test",
        method="POST",
        csrf_path="/admin/users",
        data={"action": "activate"},
    )

    assert recipient_deactivated.status_code == 303
    assert owner_deactivated.status_code == 303
    assert reactivated.status_code == 303
    with Session(engine) as session:
        assert session.get(User, recipient_id).is_active is True
        assert session.get(User, outgoing_owner_id).is_active is False
        assert session.scalar(select(DatasetShare.id)) is None
        revoked_events = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "dataset.share_revoked")
        ).all()
        assert len(revoked_events) == 2
        assert {event.actor_id for event in revoked_events} == {admin_id}
