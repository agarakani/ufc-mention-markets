import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from scripts.live import refresh_dashboard as refresh


@pytest.mark.parametrize("failure", ["quote", "schedule"])
def test_refresh_error_blocks_new_entries_but_still_settles(tmp_path, monkeypatch, failure):
    now = datetime.now(timezone.utc).isoformat()
    good = {"ticker": "GOOD", "event_date": "2099-09-19", "status": "ok",
            "quote_timestamp": now, "market_status": "active", "watch": "yes",
            "side": "yes", "yes_ask": "0.3", "side_price": "0.3"}
    bad = {"ticker": "BAD", "event_date": "2099-09-19", "status": "error",
           "error": "price request failed", "watch": "no"}
    event = {"event_ticker": "EVENT", "series_ticker": "SERIES"}
    monkeypatch.setenv("UFC_PUBLISH", "0")
    monkeypatch.setattr(refresh, "maybe_fetch_upcoming", lambda: "fresh")
    if failure == "schedule":
        def schedule_failed():
            raise RuntimeError("Official schedule unavailable")
        monkeypatch.setattr(refresh, "maybe_fetch_upcoming", schedule_failed)
        bad.update(status="ok", error="")
    monkeypatch.setattr(refresh, "build_upcoming_events", lambda: [{"date": "2099-09-19",
                        "entry_deadline": "2099-09-19T21:00:00Z", "entry_deadline_source": "https://example.test/official", "fetched_at": now}])
    monkeypatch.setattr(refresh, "discover_open_fight_events", lambda *a, **kw: [event])
    monkeypatch.setattr(refresh, "event_snapshot", lambda *a, **kw: [good, bad])
    monkeypatch.setattr(refresh, "event_metadata", lambda *a, **kw: event)
    monkeypatch.setattr(refresh, "load_phrase_trust", lambda: {})
    monkeypatch.setattr(refresh, "paper_card_groups", lambda *a: [("Test", [good, bad])])
    entries = []
    monkeypatch.setattr(refresh, "record_live_entries", lambda rows, **kw: entries.append(kw) or {})
    monkeypatch.setattr(refresh, "combine_paper_results", lambda *a: {})
    settlements = []
    monkeypatch.setattr(refresh, "settle_finished_paper_cards", lambda *a, **kw: settlements.append(kw))
    monkeypatch.setattr(refresh, "maybe_check_coverage", lambda: "")
    monkeypatch.setattr(refresh, "build_payload", lambda: {})
    monkeypatch.setattr(refresh, "write_data", lambda *a: None)

    def no_historical_work():
        raise AssertionError("Live refresh must not retrain or rewrite historical P/L")

    monkeypatch.setattr(refresh, "maybe_retrain_walkforward", no_historical_work)
    monkeypatch.setattr(refresh, "maybe_settle_money_backtest", no_historical_work)
    meta_path = tmp_path / "meta.json"
    refresh.refresh_once(SimpleNamespace(authenticated=False), None, series_ticker="SERIES",
                         event_ticker=None, fee_buffer=0.02, min_fighter_fights=15, poll_seconds=30,
                         live_path=tmp_path / "live.csv", history_path=tmp_path / "history.csv",
                         meta_path=meta_path, paper_card="auto", paper_out_root=tmp_path / "paper")
    meta = json.loads(meta_path.read_text())
    assert meta["errors"] == (["BAD: price request failed"] if failure == "quote" else ["Official schedule unavailable"])
    assert meta["paper_enabled"] is False
    assert meta["refresh_ok"] is False
    assert entries[0]["allow_entries"] is False
    assert settlements
    assert good["paper_eligible"] == "no"
    assert good["paper_block_reason"] == ("refresh_error" if failure == "quote" else "start_time_unverified")


def test_failed_schedule_fetch_keeps_old_date_and_retries_after_five_minutes(tmp_path, monkeypatch):
    from scripts.data import fetch_upcoming_events
    cache = tmp_path / "schedule.json"
    original = '{"events":[{"date":"2099-09-19"}],"fetched_at":"2026-09-15T00:00:00Z"}'
    cache.write_text(original)
    monkeypatch.setattr(fetch_upcoming_events, "OUT_DEFAULT", cache)
    attempts = []

    def fail(**kwargs):
        attempts.append(1)
        raise OSError("official schedule unavailable")

    monkeypatch.setattr(fetch_upcoming_events, "fetch_schedule", fail)
    with pytest.raises(RuntimeError, match="official schedule unavailable"):
        refresh.maybe_fetch_upcoming(now=datetime(2026, 9, 16, tzinfo=timezone.utc).timestamp())
    assert cache.read_text() == original
    failed_at = cache.with_suffix(".retry").stat().st_mtime
    with pytest.raises(RuntimeError, match="retrying"):
        refresh.maybe_fetch_upcoming(now=failed_at + 30)
    assert len(attempts) == 1
    success = {"events": [{"date": "2099-09-19"}],
               "fetched_at": datetime.fromtimestamp(failed_at + 300, timezone.utc).isoformat()}
    monkeypatch.setattr(fetch_upcoming_events, "fetch_schedule", lambda **kwargs: success)
    assert "saved" in refresh.maybe_fetch_upcoming(now=failed_at + 300)
    assert not cache.with_suffix(".retry").exists()
    assert refresh.maybe_fetch_upcoming(now=failed_at + 301) == "waiting"
    assert json.loads(cache.read_text()) == success


def test_incomplete_schedule_refreshes_sooner_than_successful_one(tmp_path, monkeypatch):
    from scripts.data import fetch_upcoming_events
    cache = tmp_path / "schedule.json"
    monkeypatch.setattr(fetch_upcoming_events, "OUT_DEFAULT", cache)
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    fresh = {"events": [{"date": "2026-09-19"}], "fetched_at": now.isoformat()}
    cache.write_text(json.dumps({**fresh, "warnings": ["Detail page unavailable"]}))
    monkeypatch.setattr(fetch_upcoming_events, "fetch_schedule", lambda **kwargs: fresh)
    assert refresh.maybe_fetch_upcoming(now=now.timestamp() + 30) == "waiting"
    assert "saved" in refresh.maybe_fetch_upcoming(now=now.timestamp() + 300)
    assert refresh.maybe_fetch_upcoming(now=now.timestamp() + 600) == "waiting"
    assert "saved" in refresh.maybe_fetch_upcoming(now=now.timestamp() + 10800)


def test_old_schedule_deadline_is_not_current():
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    assert not refresh.schedule_is_current({"fetched_at": "2026-08-15T00:00:00Z"}, now)
    assert not refresh.schedule_is_current({}, now)
    assert not refresh.schedule_is_current({"fetched_at": "2026-09-16T00:00:00Z"}, now)
    assert refresh.schedule_is_current({"fetched_at": "2026-09-15T00:00:00Z"}, now)
