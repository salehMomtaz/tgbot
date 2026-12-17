"""Daily quota tracking with atomic execution-time reservations."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import config
from .tiers import TIERS
from .store import is_subscription_active, get_settings

_QUOTA_LOCK = threading.Lock()


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _daily_limit_for(user_id: int) -> int:
    # creator unlimited
    if user_id == getattr(config, "SYSTEM_CREATOR_ID", 0):
        return 999999
    active, sub = is_subscription_active(user_id)
    if active and sub:
        tier = sub.get("tier", "free")
        return TIERS.get(tier, TIERS["free"])["daily_limit"]
    # not subscribed -> free limit if free enabled, else 0 (blocked)
    settings = get_settings()
    if not settings.get("enabled"):
        return 999999  # subscription mode off -> unlimited (legacy behavior)
    if settings.get("free_enabled"):
        return TIERS["free"]["daily_limit"]
    return 0


def _usage_for(user_id: int, date_str: str | None = None) -> int:
    from utils.gate import load_database
    date_str = date_str or _today_str()
    db = load_database()
    usage = db.get("usage", {})
    return usage.get(str(user_id), {}).get(date_str, 0)


def remaining_quota(user_id: int) -> int:
    limit = _daily_limit_for(user_id)
    used = _usage_for(user_id)
    return max(0, limit - used)


def check_quota(user_id: int) -> tuple[bool, int, int]:
    """Return (allowed, remaining, limit). Read-only; see try_consume_quota."""
    limit = _daily_limit_for(user_id)
    used = _usage_for(user_id)
    allowed = used < limit
    return allowed, max(0, limit - used), limit


def _bump_usage(db: dict, user_id: int) -> int:
    """Increment today's usage in *db* (caller holds _QUOTA_LOCK)."""
    if "usage" not in db:
        db["usage"] = {}
    uid = str(user_id)
    today = _today_str()
    if uid not in db["usage"]:
        db["usage"][uid] = {}
    db["usage"][uid][today] = db["usage"][uid].get(today, 0) + 1
    # prune old dates — keep at most 7 per user, oldest first
    for u, dates in list(db["usage"].items()):
        if len(dates) > 7:
            for old in sorted(d for d in dates.keys() if d != today)[: len(dates) - 7]:
                dates.pop(old, None)
        # also drop stray empty dicts (cheap: users who never return)
        if not dates:
            db["usage"].pop(u, None)
    return db["usage"][uid][today]


def try_consume_quota(user_id: int) -> bool:
    """Atomically reserve one daily download if quota remains.

    The old check_quota()+increment-after-success pair was a TOCTOU race:
    concurrent handlers (or a native Instagram delivery next to a queued job)
    could all observe the last slot. Callers reserve at execution start and
    call refund_quota() if the job fails before delivering anything.
    """
    from utils.gate import load_database, save_database
    limit = _daily_limit_for(user_id)
    with _QUOTA_LOCK:
        db = load_database()
        used = (db.get("usage", {}).get(str(user_id), {})
                .get(_today_str(), 0))
        if used >= limit:
            return False
        _bump_usage(db, user_id)
        save_database(db)
        return True


def refund_quota(user_id: int) -> int:
    """Undo one reservation after a failed job (never below zero)."""
    from utils.gate import load_database, save_database
    with _QUOTA_LOCK:
        db = load_database()
        usage = db.get("usage", {})
        dates = usage.get(str(user_id))
        if not dates:
            return 0
        today = _today_str()
        if dates.get(today, 0) <= 0:
            return 0
        dates[today] = dates[today] - 1
        if dates[today] == 0:
            dates.pop(today, None)
        if not dates:
            usage.pop(str(user_id), None)
        save_database(db)
        return dates.get(today, 0)
