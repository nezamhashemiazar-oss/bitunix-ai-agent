import pytest

from bitunix_agent.agent.llm import LLM, normalize_provider


@pytest.mark.parametrize("raw,url,want", [
    ("openai", None, ("openai", None)),
    ("  OpenAI ", None, ("openai", None)),
    ('"custom"', "https://x.example/v1", ("custom", "https://x.example/v1")),
    ("groq", None, ("custom", "https://api.groq.com/openai/v1")),
    ("Groq", "https://my.proxy/v1", ("custom", "https://my.proxy/v1")),
    ("claude", None, ("anthropic", None)),
    ("", None, ("openai", None)),
    ("", "https://x.example/v1", ("custom", "https://x.example/v1")),
    ("9router", "https://x.example/v1", ("custom", "https://x.example/v1")),
])
def test_normalize(raw, url, want):
    assert normalize_provider(raw, url) == want


def test_unknown_without_url_still_errors():
    with pytest.raises(ValueError):
        normalize_provider("whatever", None)


def test_llm_accepts_groq_alias():
    llm = LLM("groq", "k", "openai/gpt-oss-120b")
    assert llm.provider == "custom" and llm.base_url == "https://api.groq.com/openai/v1"
