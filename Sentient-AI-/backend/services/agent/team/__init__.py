"""The agent team: a master splits a bigger request into sub-tasks for cheaper
workers, a checker verifies each one, and the answer is written only when
master and checker approve.

Why it exists: see docs/superpowers/specs/2026-12-08-agent-team-design.md.
"""

from services.agent.team.orchestrator import TeamCall, run_team

__all__ = ["TeamCall", "run_team"]
