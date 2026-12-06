"""NYSE-session guard used by both scheduled workflow slots."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas_market_calendars as mcal

from stockscout_unified.contracts import UnifiedManifestV1

NYSE = mcal.get_calendar("NYSE")
NEW_YORK = ZoneInfo("America/New_York")
# Match the pinned Next engine same-day publication gate.
EARLIEST_PUBLISH_MINUTES_ET = 16 * 60 + 30


def latest_completed_session(now_utc: datetime | None = None) -> str:
    """Return the last actual NYSE close, including holidays and early closes."""
    now = now_utc or datetime.now(tz=UTC)
    now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    today = now.astimezone(NEW_YORK).date()
    schedule = NYSE.schedule(start_date=today - timedelta(days=14), end_date=today)
    completed = schedule.loc[schedule["market_close"] <= now]
    if completed.empty:
        raise ValueError("NYSE calendar has no completed session in the lookback")
    return completed.index[-1].date().isoformat()


@dataclass(frozen=True)
class GuardDecision:
    should_run: bool
    session_date: str | None
    reason: str


def _load_active_manifest(location: str | None) -> dict[str, Any] | None:
    if not location:
        return None
    try:
        if location.startswith(("https://", "http://")):
            request = Request(location, headers={"Cache-Control": "no-cache", "User-Agent": "StockScout-EOD/0.1"})
            with urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        else:
            payload = json.loads(Path(location).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def decide_session(
    *,
    now_utc: datetime | None = None,
    requested_date: date | None = None,
    active_manifest: str | None = None,
    force: bool = False,
    scheduled_latest: bool = False,
) -> GuardDecision:
    now = now_utc or datetime.now(tz=UTC)
    now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)

    now_et = now.astimezone(NEW_YORK)
    if scheduled_latest and (requested_date is not None or force):
        raise ValueError("Scheduled session selection cannot be combined with a date override or force")
    if scheduled_latest:
        target = date.fromisoformat(latest_completed_session(now))
    else:
        target = requested_date or now_et.date()
    # The exchange calendar is authoritative; a weekday is not necessarily a session.
    schedule = NYSE.schedule(start_date=target, end_date=target)
    if schedule.empty:
        if requested_date is not None:
            return GuardDecision(False, target.isoformat(), "not_a_nyse_session")

        # Push-based safe rollouts can happen on weekends/holidays. In that case,
        # select the most recent actual NYSE session instead of treating the
        # calendar date of the push as a failed trading session.
        lookback = NYSE.schedule(start_date=target - timedelta(days=14), end_date=target)
        if lookback.empty:
            return GuardDecision(False, target.isoformat(), "not_a_nyse_session")
        target = lookback.index[-1].date()
        schedule = NYSE.schedule(start_date=target, end_date=target)

    close = schedule.iloc[0]["market_close"].to_pydatetime().astimezone(UTC)
    if now < close:
        return GuardDecision(False, target.isoformat(), "market_not_closed")

    # Next cannot publish today's data before 16:30 ET, even on an early-close
    # day. An explicitly completed prior session follows the existing backfill rules.
    if target == now_et.date() and now_et.hour * 60 + now_et.minute < EARLIEST_PUBLISH_MINUTES_ET:
        return GuardDecision(False, target.isoformat(), "publish_window_not_open")

    current = _load_active_manifest(active_manifest)
    if scheduled_latest:
        try:
            active_day = date.fromisoformat(UnifiedManifestV1.model_validate(current).session_date)
        except ValueError:
            return GuardDecision(False, target.isoformat(), "active_manifest_unverifiable")
        if active_day > target:
            return GuardDecision(False, target.isoformat(), "newer_session_already_active")
        if active_day == target:
            return GuardDecision(False, target.isoformat(), "session_already_active")
    elif (
        not force
        and current
        and current.get("sessionDate") == target.isoformat()
        and current.get("status") == "healthy"
    ):
        return GuardDecision(False, target.isoformat(), "session_already_active")

    return GuardDecision(True, target.isoformat(), "completed_session_ready")


def write_github_outputs(decision: GuardDecision, path: str | Path) -> None:
    output = Path(path)
    with output.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"should_run={'true' if decision.should_run else 'false'}\n")
        handle.write(f"session_date={decision.session_date or ''}\n")
        handle.write(f"reason={decision.reason}\n")
