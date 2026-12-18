from services.agent.team import prompts


def test_every_prompt_is_fixed_text_with_its_json_shape():
    assert '"mode"' in prompts.TRIAGE_SYSTEM
    assert '"subtasks"' in prompts.PLAN_SYSTEM and "s1" in prompts.PLAN_SYSTEM
    assert '"verdict"' in prompts.CHECKER_INSTRUCTIONS and '"proposals"' in prompts.CHECKER_INSTRUCTIONS
    assert '"verdict"' in prompts.FINAL_CHECK_SYSTEM
    assert "<team_worker>" in prompts.WORKER_BLOCK


def test_plan_prompt_lists_tools():
    text = prompts.plan_user("Do A and B", [("web.search", "Search the web")])
    assert "web.search: Search the web" in text and "Do A and B" in text
