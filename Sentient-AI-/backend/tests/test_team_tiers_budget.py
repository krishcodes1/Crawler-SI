from services.agent.team.budget import TeamBudget
from services.agent.team.tiers import Tiers, bump


def test_cheap_uses_the_provider_default_and_others_the_chat_model():
    t = Tiers("anthropic", "claude-opus-4-8", {})
    assert t.model("cheap") == "claude-haiku-4-5"
    assert t.model("standard") == t.model("strong") == "claude-opus-4-8"


def test_ollama_and_unknown_providers_stay_on_the_chat_model():
    assert Tiers("ollama", "llama3", {}).model("cheap") == "llama3"
    assert Tiers("mistral", "mistral-large", {}).model("cheap") == "mistral-large"


def test_overrides_win_and_blank_means_automatic():
    t = Tiers("openai", "gpt-6", {"cheap_model": "", "strong_model": "gpt-6-pro"})
    assert t.model("cheap") == "gpt-6-luna"
    assert t.model("strong") == "gpt-6-pro"


def test_a_failed_model_falls_back_to_the_chat_model():
    t = Tiers("gemini", "gemini-3.1-pro", {})
    t.mark_failed("gemini-3.1-flash-lite")
    assert t.model("cheap") == "gemini-3.1-pro"
    t.mark_failed("gemini-3.1-pro")  # the chat model is never marked failed
    assert t.model("cheap") == "gemini-3.1-pro"


def test_bump():
    assert bump("cheap") == "standard" and bump("standard") == "strong" and bump("strong") == "strong"


def test_budget_reserve_and_shares():
    b = TeamBudget(total_usd=0.20)
    assert b.reserve_usd == 0.05
    assert round(b.share(4), 4) == 0.0375  # (0.20 - 0.05) / 4
    b.spend(0.10)
    assert round(b.left, 4) == 0.10
    assert b.can_start_work() is True
    b.spend(0.06)
    assert b.can_start_work() is False  # only the reserve is left
    assert b.left > 0
