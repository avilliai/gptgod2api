from __future__ import annotations

import asyncio
import math
import time
from collections import defaultdict

from .store import Store


class PoolUnavailable(Exception):
    pass


def _parse_finite_credits(account: dict) -> float | None:
    raw = account.get("credits")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _is_credits_depleted(account: dict) -> bool:
    val = _parse_finite_credits(account)
    if val is None:
        # Unknown credits (e.g., API-key-only account without OAuth): do not block.
        # Non-finite values are treated as depleted/invalid.
        return account.get("credits") is not None
    return val <= 0.0


class Pool:
    """Credits-first weighted least-connections load balancer across accounts with official API keys."""

    def __init__(self, store: Store):
        self.store = store
        self.lock = asyncio.Lock()
        self.inflight: dict[str, int] = defaultdict(int)

    async def acquire(self, excluded: set[str]) -> dict:
        async with self.lock:
            now = time.time()
            eligible = [
                a
                for a in self.store.accounts()
                if a["id"] not in excluded
                and a["enabled"]
                and a["has_api_key"]
                and a["state"] in ("ready", "cooldown")
                and a["cooldown_until"] <= now
                and self.inflight[a["id"]] < a["max_concurrency"]
                and not _is_credits_depleted(a)
            ]
            if not eligible:
                raise PoolUnavailable(
                    "没有可用账号：请先为至少一个启用账号填写官方 API Key、确保积分余额大于 0，或等待冷却/并发释放"
                )

            def _sort_key(a: dict) -> tuple:
                credits_val = _parse_finite_credits(a)
                # Prefer accounts with known positive credits (highest balance first),
                # then unknown-credit API-key-only accounts; break ties by weighted least-connections & LRU.
                return (
                    0 if credits_val is not None else 1,
                    -(credits_val if credits_val is not None else 0.0),
                    (self.inflight[a["id"]] + 1) / max(1, a["weight"]),
                    a["last_used"],
                    a["created_at"],
                )

            eligible.sort(key=_sort_key)
            account = eligible[0]
            self.inflight[account["id"]] += 1
            self.store.patch_account(account["id"], {"last_used": now})
            return account

    async def release(
        self,
        account_id: str,
        status: int = 200,
        retry_after: float = 60.0,
        message: str = "",
        insufficient_credits: bool = False,
    ):
        async with self.lock:
            self.inflight[account_id] = max(0, self.inflight[account_id] - 1)
            account = self.store.account(account_id)
            if not account:
                return
            if status == 200:
                values = {
                    "successes": account["successes"] + 1,
                    "state": "ready",
                    "last_error": "",
                    "cooldown_until": 0,
                }
            elif status == 499:
                return
            else:
                values = {"failures": account["failures"] + 1, "last_error": message[:200]}
                if status in (401, 403):
                    values["state"] = "expired"
                elif insufficient_credits or status == 402:
                    values.update(
                        state="cooldown",
                        cooldown_until=time.time() + max(600.0, min(float(retry_after), 86400.0)),
                    )
                elif status == 429 or status >= 500:
                    values.update(
                        state="cooldown",
                        cooldown_until=time.time() + max(10.0, min(float(retry_after), 86400.0)),
                    )
            self.store.patch_account(account_id, values)
