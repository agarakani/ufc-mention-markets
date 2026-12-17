import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.live import cloud_refresh
from scripts.live.cloud_refresh import is_fresh, repriced_payload
from ufc_mentions.kalshi_client import TopOfBook

NOW = "2026-07-19T22:00:00+00:00"


def payload_with_row(**overrides):
    row = {
        "ticker": "KXFIGHTMENTION-26JUL25ANKGUS-CHOKE",
        "event_ticker": "KXFIGHTMENTION-26JUL25ANKGUS",
        "phrase": "Choke",
        "model_probability": 0.30,
        "probability_source": "fight_context_model",
        "fee_buffer": 0.02,
        "data_buffer": 0.0,
        "data_risk": False,
        "trust_ok": True,
        "edge_cap": 0.15,
        "yes_ask": 0.5,
        "no_ask": 0.55,
        "watch": False,
        "snapshot_timestamp": "2026-07-19T20:00:00+00:00",
    }
    row.update(overrides)
    return {
        "generated_at": "2026-07-19T20:00:00+00:00",
        "summary": {"kalshi_snapshot_timestamp": "2026-07-19T20:00:00+00:00", "kalshi_watch_count": 0},
        "kalshi": [row],
    }


def test_repriced_payload_recomputes_edges_and_watch():
    payload = payload_with_row()
    # NO side: 1 - 0.30 = 0.70 vs no_ask 0.60 -> edge 0.10; spread 0.05; hurdle 0.07
    book = TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)
    out, updated = repriced_payload(payload, lambda ticker: book, NOW)
    assert updated == 1
    row = out["kalshi"][0]
    assert row["yes_ask"] == 0.40
    assert row["side"] == "no"
    assert abs(row["edge"] - 0.10) < 1e-9
    assert row["watch"] is True
    assert row["snapshot_timestamp"] == NOW
    assert out["summary"]["kalshi_watch_count"] == 1
    assert out["refreshed_by"] == "cloud"
    assert out["generated_at"] == NOW


def test_repriced_payload_skips_missing_books_and_history_rows():
    payload = payload_with_row(probability_source="history", model_probability=None)
    out, updated = repriced_payload(payload, lambda ticker: None, NOW)
    assert updated == 0
    assert out["kalshi"][0]["snapshot_timestamp"] == "2026-07-19T20:00:00+00:00"


def test_big_gap_stays_blocked():
    payload = payload_with_row(model_probability=0.05)
    # NO: 0.95 - 0.60 = 0.35 edge > cap 0.15 -> gap blocked, not watch
    book = TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)
    out, _ = repriced_payload(payload, lambda ticker: book, NOW)
    row = out["kalshi"][0]
    assert row["watch"] is False
    assert row["block_reason"] == "big_gap"
    assert row["gap_blocked"] is True


def test_is_fresh():
    assert is_fresh("2026-07-19T21:55:00+00:00", NOW, max_age_seconds=600)
    assert not is_fresh("2026-07-19T21:40:00+00:00", NOW, max_age_seconds=600)
    assert not is_fresh("", NOW, max_age_seconds=600)


@pytest.fixture
def published_site(tmp_path, monkeypatch):
    payload = payload_with_row()
    payload.update({
        "generated_at": "2000-01-01T00:00:00+00:00",
        "tapes": [], "trades": [], "fighters": {},
        "performance": {"equity": [], "official_trades": 0},
    })
    data = tmp_path / "data.js"
    data.write_text(cloud_refresh.serialize_data_js(payload))
    monkeypatch.setattr(sys, "argv", ["cloud_refresh.py", "--site-dir", str(tmp_path)])
    book = TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)
    monkeypatch.setattr(cloud_refresh, "KalshiClient", lambda: SimpleNamespace(get_orderbook=lambda ticker: book))
    monkeypatch.setattr(cloud_refresh, "refresh_catalog", lambda payload, client, now_iso: payload)
    return data


def test_cloud_publish_keeps_file_unchanged_when_input_is_invalid(published_site):
    payload = cloud_refresh.parse_data_js(published_site.read_text())
    payload["performance"]["official_trades"] = 10
    published_site.write_text(cloud_refresh.serialize_data_js(payload))
    before = published_site.read_bytes()
    with pytest.raises(ValueError, match="official_trades"):
        cloud_refresh.main()
    assert published_site.read_bytes() == before


def test_cloud_publish_validates_candidate_not_only_input(published_site, monkeypatch):
    before = published_site.read_bytes()

    def bad_candidate(payload, fetch_book, now_iso):
        payload["performance"]["official_trades"] = 10
        return payload, 1

    monkeypatch.setattr(cloud_refresh, "repriced_payload", bad_candidate)
    with pytest.raises(ValueError, match="official_trades"):
        cloud_refresh.main()
    assert published_site.read_bytes() == before


def test_cloud_publish_writes_valid_candidate(published_site):
    assert cloud_refresh.main() == 0
    payload = cloud_refresh.parse_data_js(published_site.read_text())
    assert payload["kalshi"][0]["yes_ask"] == 0.40
    assert payload["refreshed_by"] == "cloud"
    assert payload["performance"] == {"equity": [], "official_trades": 0}


def test_cloud_can_discover_new_markets_without_inventing_model_predictions(monkeypatch):
    schedule = {"events": [{"name": "UFC 999", "date": "2026-09-19", "source_url": "https://example.test"}]}
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", lambda: schedule)
    event = {"event_ticker": "KXFIGHTMENTION-26SEP19ONETWO", "series_ticker": "KXFIGHTMENTION",
             "title": "What will announcers say during One vs Two UFC Fight?"}
    market = {"ticker": "KXFIGHTMENTION-26SEP19ONETWO-CHOK", "status": "active", "yes_sub_title": "Choke"}
    client = SimpleNamespace(scan_events=lambda **kwargs: [event], get_markets=lambda **kwargs: [market])
    payload = {"kalshi": [], "fighters": {}, "tapes": [], "trades": []}
    out = cloud_refresh.refresh_catalog(payload, client, "2026-09-15T00:00:00Z")
    assert out["kalshi_cards"][0]["card_title"] == "UFC 999"
    assert out["kalshi"][0]["model_probability"] is None
    assert out["kalshi"][0]["watch"] is False
    assert out["fighters"]["one"]["name"] == "One"
    assert out["live_status"]["source"] == "cloud"
    assert out["live_status"]["paper_enabled"] is False


def test_unmodeled_market_still_gets_real_buy_prices():
    payload = payload_with_row(model_probability=None, probability_source="unavailable")
    book = TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)
    out, updated = repriced_payload(payload, lambda ticker: book, NOW)
    assert updated == 1 and out["kalshi"][0]["yes_ask"] == 0.40
    assert out["kalshi"][0]["model_probability"] is None
    assert out["kalshi"][0]["watch"] is False


def test_missing_live_book_cannot_keep_an_old_watch_call():
    payload = payload_with_row(watch=True)
    out, _ = repriced_payload(payload, lambda ticker: None, NOW)
    assert out["kalshi"][0]["watch"] is False
    assert out["kalshi"][0]["yes_ask"] is None


def test_cloud_card_totals_follow_new_quotes_and_do_not_fake_collector_heartbeat():
    payload = payload_with_row(event_date="2026-07-25", fighter_1="One", fighter_2="Two")
    payload["live_status"] = {"collector_checked_at": "2026-07-18T00:00:00Z", "paper_enabled": True}
    payload["kalshi_meta"] = {"events": []}
    payload["upcoming_events"] = [{"name": "UFC Test", "date": "2026-07-25"}]
    book = TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)
    out, _ = repriced_payload(payload, lambda ticker: book, NOW)
    assert out["kalshi_cards"][0]["watch_count"] == 1
    assert out["kalshi_cards"][0]["priced_count"] == 1
    assert out["live_status"]["collector_checked_at"] == "2026-07-18T00:00:00Z"
    assert out["live_status"]["paper_enabled"] is False


@pytest.mark.parametrize("failed_tickers", [{"BAD"}, {"BAD", "GOOD"}])
def test_cloud_quote_failures_are_visible_not_reported_as_ready(failed_tickers):
    payload = payload_with_row(ticker="BAD")
    payload["kalshi"].append(dict(payload["kalshi"][0], ticker="GOOD"))
    payload["live_status"] = {"state": "ready", "error": ""}

    def fetch(ticker):
        if ticker in failed_tickers:
            raise OSError("price service unavailable")
        return TopOfBook(yes_bid=0.35, yes_ask=0.40, no_bid=0.55, no_ask=0.60)

    out, _ = repriced_payload(payload, fetch, NOW)
    assert out["live_status"]["state"] == "error"
    assert str(len(failed_tickers)) in out["live_status"]["error"]
    for row in out["kalshi"]:
        if row["ticker"] in failed_tickers:
            assert row["yes_ask"] is None and row["watch"] is False


def test_one_sided_book_removes_prior_comparisons_without_hiding_available_ask():
    payload = payload_with_row(watch=True, side="yes", spread=0.05, hurdle=0.07, yes_edge=.12, no_edge=-.17,
                               gap_blocked=True, previous_yes_ask=.31)
    book = TopOfBook(yes_bid=None, yes_ask=.25, no_bid=.75, no_ask=None)
    out, count = repriced_payload(payload, lambda ticker: book, NOW)
    row = out["kalshi"][0]
    assert count == 0 and row["yes_ask"] == .25
    assert not row["watch"] and row["side"] == "" and row["no_ask"] is None
    assert row["spread"] is row["hurdle"] is row["yes_edge"] is row["no_edge"] is None
    assert not row["gap_blocked"] and row["previous_yes_ask"] is None
    assert out["summary"]["kalshi_watch_count"] == 0


def test_book_failure_cannot_keep_old_quote_time_or_summary():
    payload = payload_with_row(watch=True, quote_timestamp=NOW)
    payload["summary"].update(kalshi_watch_count=1, kalshi_priced_count=1)
    out, _ = repriced_payload(payload, lambda ticker: None, NOW)
    assert not out["live_status"]["quotes_at"]
    assert not out["summary"]["kalshi_snapshot_timestamp"]
    assert out["summary"]["kalshi_watch_count"] == out["summary"]["kalshi_priced_count"] == 0


def test_fresh_collector_does_not_mask_months_old_schedule(published_site, monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = cloud_refresh.parse_data_js(published_site.read_text())
    payload["live_status"] = {"source": "local", "checked_at": now, "paper_enabled": True}
    payload["upcoming_events"] = [{"date": "2099-01-01", "name": "Old card", "fetched_at": "2000-01-01T00:00:00Z"}]
    published_site.write_text(cloud_refresh.serialize_data_js(payload))
    schedule = {"events": [{"date": "2099-01-01", "name": "New card"}], "fetched_at": now}
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", lambda: schedule)
    assert cloud_refresh.main() == 0
    out = cloud_refresh.parse_data_js(published_site.read_text())
    assert out["upcoming_events"] == [dict(schedule["events"][0], fetched_at=now)]
    assert out["kalshi_cards"][-1]["card_title"] == "New card"
    assert out["live_status"]["checked_at"] == now
    assert out["live_status"]["source"] == "local"
    assert out["live_status"]["paper_enabled"] is True
    assert out["kalshi"][0]["snapshot_timestamp"] == payload["kalshi"][0]["snapshot_timestamp"]
    before = published_site.read_bytes()
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", lambda: pytest.fail("fresh schedule fetched twice"))
    assert cloud_refresh.main() == 0
    assert before == published_site.read_bytes()


def test_schedule_error_keeps_saved_dates_and_still_refreshes_markets(monkeypatch):
    def broken():
        raise ValueError("schedule unavailable")
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", broken)
    previous = {"date": "2026-07-25", "name": "Card", "fetched_at": "2026-06-21T00:00:00Z"}
    payload = {"upcoming_events": [previous]}
    out = cloud_refresh.refresh_catalog(payload, SimpleNamespace(scan_events=lambda **kwargs: []), NOW)
    assert out["upcoming_events"] == [previous]
    assert out["live_status"]["checked_at"] == NOW
    assert out["live_status"]["schedule_error"]
    assert not out["live_status"]["paper_enabled"]


def test_discovery_error_keeps_snapshot_time_and_disables_watch(published_site, monkeypatch):
    def broken(*args, **kwargs):
        raise cloud_refresh.KalshiError("incomplete discovery")
    payload = cloud_refresh.parse_data_js(published_site.read_text())
    payload["kalshi"][0].update(watch=True, paper_eligible=True)
    payload["live_status"] = {"checked_at": NOW, "paper_enabled": True}
    published_site.write_text(cloud_refresh.serialize_data_js(payload))
    monkeypatch.setattr(cloud_refresh, "refresh_catalog", broken)
    assert cloud_refresh.main() == 0
    out = cloud_refresh.parse_data_js(published_site.read_text())
    assert out["generated_at"] == payload["generated_at"]
    assert out["live_status"]["checked_at"] == NOW
    assert not out["live_status"]["paper_enabled"] and out["live_status"]["error"]
    assert not out["kalshi"][0]["watch"] and not out["kalshi"][0]["paper_eligible"]


def test_unchanged_ticker_with_different_fighters_or_rules_drops_prediction(monkeypatch):
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", lambda: {"events": [{"date": "2026-07-25", "name": "UFC"}]})
    payload = payload_with_row(event_date="2026-07-25", fighter_1="One", fighter_2="Two", rules_primary="Old")
    row = payload["kalshi"][0]
    event = {"event_ticker": row["event_ticker"], "series_ticker": "KXFIGHTMENTION",
             "title": "What will announcers say during One vs Two UFC Fight?"}
    market = {"ticker": row["ticker"], "status": "active", "yes_sub_title": "Choke", "rules_primary": "Old"}
    nqe = dict(market, ticker=event["event_ticker"] + "-NQE", yes_sub_title="Event does not qualify")
    client = SimpleNamespace(scan_events=lambda **kwargs: [event], get_markets=lambda **kwargs: [market, market, nqe])
    out = cloud_refresh.refresh_catalog(payload, client, "2026-07-26T02:00:00Z")
    assert len(out["kalshi"]) == 1
    assert out["kalshi"][0]["model_probability"] == .30
    market["rules_primary"] = "New"
    out = cloud_refresh.refresh_catalog(payload, client, "2026-07-26T02:30:00Z")
    assert out["kalshi"][0]["model_probability"] is None
    assert out["kalshi"][0]["watch"] is False
    out["kalshi"][0].update(model_probability=.30, probability_source="fight_context_model")
    market["title"] = "What will announcers say during One vs Three UFC Fight?"
    out = cloud_refresh.refresh_catalog(payload, client, "2026-07-26T03:00:00Z")
    assert out["kalshi"][0]["fighter_2"] == "Three"
    assert out["kalshi"][0]["model_probability"] is None
