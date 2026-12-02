import base64
from collections.abc import Iterator

import pytest

from app.config import get_settings

TEST_MFA_ENCRYPTION_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")


@pytest.fixture(autouse=True)
def set_mfa_test_encryption_key(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setenv("MFA_ENCRYPTION_KEY", TEST_MFA_ENCRYPTION_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
