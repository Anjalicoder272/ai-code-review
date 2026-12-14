import fakeredis
import pytest

from app.config import Settings
from app.store import ReviewStore


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        github_webhook_secret="test-secret",
        github_token="test-token",
        admin_api_key="admin-key",
    )


@pytest.fixture
def store() -> ReviewStore:
    return ReviewStore(fakeredis.FakeRedis(decode_responses=True), dedupe_ttl=3600, record_ttl=3600)
