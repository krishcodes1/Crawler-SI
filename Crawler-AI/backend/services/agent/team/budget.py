"""The USD pool of one team task: a quarter is held back for checking and
writing the answer; the rest is shared among the workers.

Why it exists: a team makes many model calls, and the owner's limit
(Settings → Permissions → agent_team) is for the whole task, not per call.
"""

from __future__ import annotations

from dataclasses import dataclass

RESERVE = 0.25


@dataclass
class TeamBudget:
    total_usd: float
    spent_usd: float = 0.0

    @property
    def reserve_usd(self) -> float:
        return self.total_usd * RESERVE

    @property
    def left(self) -> float:
        return max(0.0, self.total_usd - self.spent_usd)

    def spend(self, usd: float) -> None:
        self.spent_usd += max(0.0, usd)

    def can_start_work(self) -> bool:
        """Whether a worker may start: something beyond the reserve is left."""
        return self.left > self.reserve_usd

    def share(self, workers_left: int) -> float:
        """One worker's limit: what is left beyond the reserve, split evenly
        (an earlier worker's unspent share returns to the pool)."""
        return max(0.0, self.left - self.reserve_usd) / max(1, workers_left)
