"""What a person has spent on AI today against the owner's daily limit
(capability daily_spend_cap, backlog B2), and the fixed words its refusal,
its 80% line and /budget use.

Why it exists: the runtime's check at the start of a turn, the warning at its
end and /budget on the web chat, Telegram and Slack must read one figure, the
one /usage shows for today (usage_summary, counted from midnight in the
person's time zone), so none of them can disagree.

Connects to: services/usage/summary.py, services/capabilities/daily_spend_cap.py,
the installation service (the switch and the limit) and models/user.py (the
person's time zone).
Used by: main.py (AgentRuntime.use_daily_budget and the channels' /budget),
api/routes/agent.py (/budget in the web chat) and services/agent/runtime.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone, tzinfo
from typing import Any, Callable, NamedTuple, Optional

from sqlalchemy import select

from services.capabilities.daily_spend_cap import DAILY_SPEND_SETTINGS_DEFAULTS, KEY
from services.usage.summary import UTC, usage_summary

# The share of the limit at which a turn's reply gains the warning line.
WARN_AT = 0.8
NO_LIMIT = "No daily limit"
NOT_AVAILABLE = "The daily AI budget isn't available right now."


class DailyBudget(NamedTuple):
    """One person's day: what /usage shows as spent today, the limit, and
    the person's local date (the warning's once-a-day key)."""

    spent_usd: float
    limit_usd: float
    day: str


async def daily_budget(
    db: Any, installation: Any, user_id: str, *, now: Optional[datetime] = None
) -> Optional[DailyBudget]:
    """*user_id*'s spend today against the limit, or None while the
    capability is off (or there is no installation service to ask). "Today"
    starts at midnight in the person's time zone (users.timezone), UTC when
    they have none, as /usage counts it."""
    if installation is None or KEY not in await installation.enabled_keys():
        return None
    settings = await installation.capability_settings(KEY)
    cents = settings.get("daily_limit_cents", DAILY_SPEND_SETTINGS_DEFAULTS["daily_limit_cents"])
    owner = uuid.UUID(str(user_id))
    tz = await person_zone(db, owner) or UTC
    now = now or datetime.now(timezone.utc)
    # ponytail: the whole /usage summary per turn (one GROUP BY over the
    # person's replies), so the two figures can never differ; a today-only
    # query if it ever shows up in turn latency.
    today = (await usage_summary(db, owner, now=now, tz=tz))["windows"]["today"]
    spent = float(today["estimated_cost_usd"] or 0.0)
    return DailyBudget(spent, int(cents) / 100, now.astimezone(tz).date().isoformat())


async def person_zone(db: Any, owner: uuid.UUID) -> Optional[tzinfo]:
    """The person's time zone (users.timezone), or None when they have none
    or it is not a zone: where their "today" starts for /budget and /usage."""
    from models.user import User
    from services.scheduler.timezones import parse_zone

    zone = await db.scalar(select(User.timezone).where(User.id == owner))
    return parse_zone(zone)[0] if zone else None


def budget_text(budget: Optional[DailyBudget]) -> str:
    """/budget's reply. The share is rounded down, so it never reads 100%
    while a turn can still run."""
    if budget is None:
        return NO_LIMIT
    share = int(budget.spent_usd / budget.limit_usd * 100) if budget.limit_usd > 0 else 100
    return (
        f"Today: ${budget.spent_usd:,.2f} of ${budget.limit_usd:,.2f} ({share}%). "
        "Resets at midnight your time."
    )


def refusal_text(budget: DailyBudget) -> str:
    """What a turn at or over the limit answers instead of calling a model."""
    return (
        f"You've reached today's AI budget of ${budget.limit_usd:,.2f}, so I've stopped for "
        "today. The owner can raise it in Settings → Permissions."
    )


def stopped_there_text(budget: DailyBudget, done: str) -> str:
    """The turn resumed after an approval, at or over the limit: *done* (what
    the approved call did, one sentence) and no model call after it."""
    return f"{done} You've reached today's AI budget of ${budget.limit_usd:,.2f}, so I've stopped there."


def skip_text(budget: DailyBudget) -> str:
    """The notice for a background run (scheduled task, trigger, errand) the
    cap skipped before it started."""
    return (
        f"Skipped: today's AI budget of ${budget.limit_usd:,.2f} is used up. It resets at "
        "midnight your time; the owner can raise it in Settings → Permissions."
    )


def warning_text(budget: DailyBudget) -> str:
    return f"You've used 80% of today's ${budget.limit_usd:,.2f} AI budget."


# The day each person was last warned.
# ponytail: this process's memory, so a restart can warn once more that day;
# a column on users if that ever matters.
_warned: dict[str, str] = {}


def warn_now(user_id: str, budget: DailyBudget, turn_cost_usd: float) -> bool:
    """Whether this turn's reply gains the 80% line: today's spend with this
    turn's cost is at or past 80% and still under the limit, and the person
    was not warned yet today."""
    spent = budget.spent_usd + turn_cost_usd
    if _warned.get(user_id) == budget.day or not WARN_AT * budget.limit_usd <= spent < budget.limit_usd:
        return False
    _warned[user_id] = budget.day
    return True


def budget_replier(app: Any, session_factory: Callable[[], Any]) -> Callable[[str], Any]:
    """/budget for a chat channel (Telegram, Slack): user id -> the reply,
    read through the app's installation service at the time of asking."""

    async def reply(user_id: str) -> str:
        async with session_factory() as db:
            installation = getattr(app.state, "installation", None)
            return budget_text(await daily_budget(db, installation, user_id))

    return reply
