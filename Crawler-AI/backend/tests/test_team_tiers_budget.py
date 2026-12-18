from services.agent.team.budget import TeamBudget
from services.agent.team.tiers import Tiers, bump


def test_cheap_uses_the_provider_default_and_others_the_chat_model():
    t = Tiers("anthropic", "claude-opus-4-8", {})
    assert t.model("cheap") == "claude-haiku-5-5"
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


# What a team run stores as its exact cost (second review): each call on its
# own model's list price, None once any call's model has none; the team's
# limit still charges an unpriced call at the highest listed rates.

UNPRICED = "mistral-medium-2610"
CALL = {"input_tokens": 60_000, "output_tokens": 1_500}


def test_an_unpriced_call_counts_against_the_limit_but_leaves_no_exact_cost():
    from services.agent.team.orchestrator import _Ledger
    from services.usage.pricing import estimate_turn_cost_usd

    assert estimate_turn_cost_usd("mistral", UNPRICED, CALL) is None
    ledger = _Ledger(provider="mistral", strong_model=UNPRICED, budget=TeamBudget(total_usd=10.0), sink=None)
    ledger.spend(UNPRICED, CALL)
    assert ledger.budget.spent_usd > 0
    assert ledger.priced_usd is None


def test_priced_calls_are_summed_each_on_its_own_model():
    from services.agent.team.orchestrator import _Ledger
    from services.usage.pricing import estimate_turn_cost_usd

    ledger = _Ledger(provider="anthropic", strong_model="claude-sonnet-4-6", budget=TeamBudget(total_usd=10.0), sink=None)
    for model in ("claude-haiku-4-5", "claude-sonnet-4-6"):
        ledger.spend(model, CALL)
    expected = sum(estimate_turn_cost_usd("anthropic", m, CALL) for m in ("claude-haiku-4-5", "claude-sonnet-4-6"))
    assert ledger.priced_usd == ledger.budget.spent_usd == expected


def test_the_callers_meter_hears_what_the_limit_counted_after_every_call():
    from services.agent.runtime import TurnUsage
    from services.agent.team.orchestrator import _Ledger

    meter = TurnUsage()
    ledger = _Ledger(
        provider="anthropic",
        strong_model="claude-sonnet-4-6",
        budget=TeamBudget(total_usd=10.0),
        sink=None,
        meter=meter,
    )
    assert meter.spent_usd is None  # a turn the team has not billed anything on
    ledger.spend("claude-haiku-4-5", CALL)
    first = meter.spent_usd
    ledger.spend("claude-sonnet-4-6", CALL)
    assert first and meter.spent_usd == ledger.budget.spent_usd > first
