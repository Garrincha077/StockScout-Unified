from __future__ import annotations

import json
from datetime import UTC, date, datetime

from stockscout_eod.session import decide_session, latest_completed_session, write_github_outputs


def test_latest_completed_session_observes_close_holidays_and_early_close() -> None:
    assert latest_completed_session(datetime(2026, 10, 2, 8, tzinfo=UTC)) == "2026-10-01"
    assert latest_completed_session(datetime(2026, 10, 2, 20, tzinfo=UTC)) == "2026-10-02"
    assert latest_completed_session(datetime(2026, 12, 25, 21, tzinfo=UTC)) == "2026-12-24"
    assert latest_completed_session(datetime(2026, 11, 27, 17, 59, tzinfo=UTC)) == "2026-11-25"
    assert latest_completed_session(datetime(2026, 11, 27, 18, tzinfo=UTC)) == "2026-11-27"


def test_guard_waits_for_close_then_allows_completed_session() -> None:
    before = decide_session(now_utc=datetime(2026, 8, 21, 19, 30, tzinfo=UTC))
    after = decide_session(now_utc=datetime(2026, 8, 21, 20, 30, tzinfo=UTC))
    assert before.reason == "market_not_closed"
    assert before.should_run is False
    assert after == after.__class__(True, "2026-08-21", "completed_session_ready")


def test_guard_matches_next_same_day_publish_window_in_winter_and_summer() -> None:
    for year, month, day, utc_hour in ((2026, 12, 3, 21), (2026, 8, 21, 20)):
        before = decide_session(now_utc=datetime(year, month, day, utc_hour, 29, tzinfo=UTC))
        after = decide_session(now_utc=datetime(year, month, day, utc_hour, 30, tzinfo=UTC))
        assert not before.should_run
        assert before.reason == "publish_window_not_open"
        assert after.should_run


def test_guard_respects_early_close_and_prior_session_replay() -> None:
    early_close_day = date(2026, 11, 27)
    before_window = decide_session(now_utc=datetime(2026, 11, 27, 18, 30, tzinfo=UTC))
    assert before_window.reason == "publish_window_not_open"
    after_window = decide_session(now_utc=datetime(2026, 11, 27, 21, 30, tzinfo=UTC))
    assert after_window.should_run
    next_morning = decide_session(
        now_utc=datetime(2026, 11, 28, 14, tzinfo=UTC),
        requested_date=early_close_day,
    )
    assert next_morning.should_run


def test_guard_uses_latest_session_for_weekend_safe_rollout() -> None:
    decision = decide_session(now_utc=datetime(2026, 8, 29, 20, 47, tzinfo=UTC))
    assert decision == decision.__class__(True, "2026-08-28", "completed_session_ready")


def test_guard_skips_holiday_and_already_active_session(tmp_path) -> None:
    holiday = decide_session(
        now_utc=datetime(2026, 12, 25, 23, 0, tzinfo=UTC),
        requested_date=date(2026, 12, 25),
    )
    assert holiday.reason == "not_a_nyse_session"

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"sessionDate": "2026-08-21", "status": "healthy"}),
        encoding="utf-8",
    )
    decision = decide_session(
        now_utc=datetime(2026, 8, 21, 20, 30, tzinfo=UTC),
        requested_date=date(2026, 8, 21),
        active_manifest=str(manifest),
    )
    assert decision.reason == "session_already_active"

    output = tmp_path / "github-output.txt"
    write_github_outputs(decision, output)
    assert "should_run=false" in output.read_text(encoding="utf-8")


def _write_unified_pointer(path, session: str):
    from stockscout_unified.contracts import MODE_SPECS

    path.write_text(json.dumps({
        "manifestVersion": 1,
        "schemaVersion": "stockscout-unified/v1",
        "sessionDate": session,
        "runId": f"{session}-eod-1",
        "generatedAt": f"{session}T22:00:00Z",
        "status": "healthy",
        "modes": {
            name: {
                "mode": name, "label": spec.label, "priceBasis": spec.price_basis, "status": "healthy",
                "manifestPath": f"modes/{name}/manifest.json", "manifestSha256": "a" * 64,
                "manifestBytes": 1, "candidates": 1, "excluded": 0, "chartCoveragePct": 100,
                "sourceCommit": spec.source_commit, "ranking": spec.ranking,
            }
            for name, spec in MODE_SPECS.items()
        },
    }), encoding="utf-8")
    return str(path)


def test_scheduled_fallback_selects_friday_and_deduplicates(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    now = datetime(2026, 12, 5, 8, 17, tzinfo=UTC)  # Saturday at 03:17 New York.
    for active, expected in (
        ("2026-12-03", (True, "completed_session_ready")),
        ("2026-12-04", (False, "session_already_active")),
        ("2026-12-07", (False, "newer_session_already_active")),
    ):
        result = decide_session(
            now_utc=now, active_manifest=_write_unified_pointer(path, active), scheduled_latest=True,
        )
        assert result.session_date == "2026-12-04"
        assert (result.should_run, result.reason) == expected


def test_scheduled_fallback_fails_closed_for_unverifiable_pointer(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    now = datetime(2026, 12, 5, 8, 17, tzinfo=UTC)
    for payload in (None, "not json", "[]", '{"sessionDate":"2026-12-03","status":"healthy"}'):
        if payload is not None:
            path.write_text(payload, encoding="utf-8")
        result = decide_session(now_utc=now, active_manifest=str(path), scheduled_latest=True)
        assert not result.should_run
        assert result.reason == "active_manifest_unverifiable"
    result = decide_session(
        now_utc=now, active_manifest=_write_unified_pointer(path, "2026-02-31"), scheduled_latest=True,
    )
    assert result.reason == "active_manifest_unverifiable"


def test_scheduled_slot_handles_early_close_holiday_and_midnight_delay(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    active = _write_unified_pointer(path, "2026-11-25")
    before_window = decide_session(
        now_utc=datetime(2026, 11, 27, 21, 29, tzinfo=UTC),
        active_manifest=active, scheduled_latest=True,
    )
    assert before_window.reason == "publish_window_not_open"
    after_midnight = decide_session(
        now_utc=datetime(2026, 11, 28, 5, 15, tzinfo=UTC),
        active_manifest=active, scheduled_latest=True,
    )
    assert after_midnight.should_run
    assert after_midnight.session_date == "2026-11-27"
    holiday = decide_session(
        now_utc=datetime(2026, 11, 26, 21, 43, tzinfo=UTC),
        active_manifest=active, scheduled_latest=True,
    )
    assert holiday.reason == "session_already_active"


def test_scheduled_unverifiable_manifest_returns_nonzero_to_actions(tmp_path) -> None:
    from stockscout_eod.cli import main

    output = tmp_path / "github-output.txt"
    result = main([
        "guard", "--scheduled-latest", "--active-manifest", str(tmp_path / "missing.json"),
        "--now", "2026-12-05T08:17:00+00:00", "--github-output", str(output),
    ])
    assert result == 1
    assert "should_run=false" in output.read_text(encoding="utf-8")


def test_scheduled_slots_share_eod_concurrency_and_guard() -> None:
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/eod.yml").read_text(encoding="utf-8")
    )
    assert workflow[True]["schedule"] == [
        {"cron": "43 16 * * 1-5", "timezone": "America/New_York"},
        {"cron": "17 3 * * 2-6", "timezone": "America/New_York"},
    ]
    assert workflow["concurrency"] == {"group": "stockscout-unified-eod", "cancel-in-progress": False}
    guard = next(step for step in workflow["jobs"]["prepare"]["steps"] if step.get("id") == "guard")
    assert '"$GITHUB_EVENT_NAME" = "schedule"' in guard["run"]
    assert "args+=(--scheduled-latest)" in guard["run"]
