import pytest

from app.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", []), ("a, b", ["a", "b"]), ('["a", "b"]', ["a", "b"])],
)
def test_list_settings_load_from_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("API_KEYS", raw)
    monkeypatch.setenv("BLOCKED_DOMAINS", raw)
    settings = Settings(_env_file=None)
    assert settings.api_keys == expected
    assert settings.blocked_domains == expected


def test_blank_optional_settings_are_unset(monkeypatch):
    for name in ("LLM_BASE_URL", "SEARXNG_URL", "BROWSER_USER_AGENT"):
        monkeypatch.setenv(name, "")
    settings = Settings(_env_file=None)
    assert settings.llm_base_url is None
    assert settings.searxng_url is None
    assert settings.browser_user_agent is None
