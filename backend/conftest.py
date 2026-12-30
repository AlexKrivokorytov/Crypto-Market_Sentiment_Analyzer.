"""
Pytest configuration and shared fixtures.
Sets up the testing environment, asyncio event loops, and database mocks.
"""

import pytest

from backend.app.core.seed import (
    DEFAULT_CRYPTO_LEXICON,
    DEFAULT_MULTI_WORD_LEXICON,
    get_default_assets,
)
from backend.app.schemas.registry import AssetConfig, LexiconConfig
from backend.app.services.registry import dynamic_registry
from backend.app.services.sentiment_engine import sentiment_engine


@pytest.fixture(autouse=True)
def default_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serves the default assets and lexicon from memory instead of MongoDB."""
    lexicon = LexiconConfig(
        id="global",
        crypto_lexicon=DEFAULT_CRYPTO_LEXICON,
        multi_word_lexicon=DEFAULT_MULTI_WORD_LEXICON,
    )
    assets = [AssetConfig(**cfg) for cfg in get_default_assets()]
    monkeypatch.setattr(dynamic_registry, "_cached_assets", assets)
    monkeypatch.setattr(dynamic_registry, "_cached_lexicon", lexicon)
    monkeypatch.setattr(sentiment_engine, "crypto_lexicon", DEFAULT_CRYPTO_LEXICON)
    monkeypatch.setattr(
        sentiment_engine, "multi_word_lexicon", DEFAULT_MULTI_WORD_LEXICON
    )


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """
    Configures the async backend for tests using anyio.
    This replaces the deprecated pytest-asyncio strict mode.
    """
    return "asyncio"
