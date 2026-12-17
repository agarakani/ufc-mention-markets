#!/usr/bin/env python3
"""Freshen the published site's prices/edges from the cloud while the Mac sleeps.

Reads the published data.js (the site is its own feed), fetches current Kalshi
order books for every fight-model market, recomputes edges and watch calls with
the SAME entry rules as the live refresher, and rewrites data.js. Display-only:
never records price history, paper entries, or anything on main.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ufc_mentions.entry_rules import EDGE_CAP_DEFAULT, watch_decision
from ufc_mentions.kalshi_client import KalshiClient, KalshiError, TopOfBook
from ufc_mentions.payload_validation import DATA_PREFIX, load_payload, validate_payload
from ufc_mentions.build_dashboard_data import (
    build_kalshi_cards, build_stamp, complete_fighter_identities, flatten_card_fights,
    merge_scheduled_cards, parse_event_fighters, summarize,
)
from ufc_mentions.fight_series import is_fight_mention_event
from ufc_mentions.kalshi_mentions import RuleParseError, event_date_from_ticker, phrase_forms_from_rules
from ufc_mentions.forecast import enrich_forecasts
from ufc_mentions.settlement_history import refresh_history
from scripts.data.fetch_upcoming_events import EASTERN, fetch_schedule
from scripts.live.cloud_model import apply_cloud_model

SCHEDULE_AGE_SECONDS = 3 * 3600
MAX_AGE_SECONDS = 10 * 60


def parse_data_js(text: str) -> dict:
    body = text.strip()
    if body.startswith(DATA_PREFIX):
        body = body[len(DATA_PREFIX):]
    return json.loads(body.rstrip().rstrip(";"))


def serialize_data_js(payload: dict) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return f"{DATA_PREFIX}{body};\n"


def is_fresh(generated_at: str, now_iso: str, *, max_age_seconds: int = MAX_AGE_SECONDS) -> bool:
    try:
        generated = datetime.fromisoformat(str(generated_at))
        now = datetime.fromisoformat(now_iso)
    except ValueError:
        return False
    if generated.tzinfo is None or now.tzinfo is None:
        return False
    return 0 <= (now - generated).total_seconds() < max_age_seconds


def refresh_schedule(payload: dict, now_iso: str) -> None:
    """A collector heartbeat says nothing about the age of the UFC schedule."""
    status = payload.setdefault("live_status", {})
    today = datetime.fromisoformat(now_iso).astimezone(EASTERN).date().isoformat()
    previous = [event for event in payload.get("upcoming_events") or [] if event.get("date", "") >= today]
    payload["upcoming_events"] = previous
    if previous and all(is_fresh(event.get("fetched_at", ""), now_iso, max_age_seconds=SCHEDULE_AGE_SECONDS)
                        for event in previous):
        return
    try:
        schedule = fetch_schedule()
        if not schedule.get("events"):
            raise ValueError("empty UFC schedule")
    except Exception as exc:
        print(f"UFC schedule unavailable: {exc}", file=sys.stderr)
        status["schedule_error"] = "UFC schedule unavailable. Showing saved dates where available."
        return
    status.pop("schedule_error", None)
    status["schedule_warnings"] = len(schedule.get("warnings") or [])
    stamp = schedule.get("fetched_at") or now_iso
    events = [dict(event, fetched_at=stamp) for event in schedule["events"]]
    # After midnight UTC an ongoing US card may already have left the UFC list.
    if today < now_iso[:10] and all(event["date"] != today for event in events):
        events = [event for event in previous if event["date"] == today] + events
    payload["upcoming_events"] = events


def rebuild_board(payload: dict) -> None:
    rows = payload.get("kalshi") or []
    meta = payload.get("kalshi_meta") or {}
    cards = merge_scheduled_cards(build_kalshi_cards(meta, rows, set()), payload.get("upcoming_events") or [])
    payload["kalshi_cards"] = cards
    payload["kalshi_events"] = flatten_card_fights(cards)
    payload.setdefault("summary", {}).update(summarize(
        rows, payload["kalshi_events"], cards, meta, payload.get("kalshi_audit_summary") or {},
        payload.get("kalshi_context_backtest_summary") or {}, payload.get("tracking_cards") or [],
        payload.get("tracking_positions") or [],
    ))


def refresh_catalog(payload: dict, client: KalshiClient, now_iso: str) -> dict:
    """Use a complete discovery pass so a partial scan cannot erase listings."""
    refresh_schedule(payload, now_iso)
    today = datetime.fromisoformat(now_iso).astimezone(EASTERN).date().isoformat()
    events = [event for event in client.scan_events(require_complete=True)
              if is_fight_mention_event(event)
              and (event_date_from_ticker(event.get("event_ticker", "")) or today) >= today]
    previous = {row.get("ticker"): row for row in payload.get("kalshi") or []}
    rows = []
    seen = set()
    for event in events:
        event_date = event_date_from_ticker(event.get("event_ticker", "")) or ""
        markets = client.get_markets(event_ticker=event["event_ticker"])
        for market in markets:
            if market.get("status") not in {"open", "active"} or market.get("result"):
                continue
            ticker = market.get("ticker", "")
            if not ticker or ticker in seen:
                continue
            phrase = str((market.get("custom_strike") or {}).get("Word") or market.get("yes_sub_title") or "")
            if ticker.endswith("-NQE") or phrase.strip().casefold() == "event does not qualify":
                continue
            try:
                phrase = " / ".join(phrase_forms_from_rules(market))
            except RuleParseError:
                # A listing with unrecognized rules can still show its exchange price.
                pass
            seen.add(ticker)
            fighter_1, fighter_2 = parse_event_fighters(market.get("title", ""))
            if not fighter_1 or not fighter_2:
                fighter_1, fighter_2 = parse_event_fighters(event.get("title", ""))
            if fighter_1 and fighter_2:
                event.update(fighter_1=fighter_1, fighter_2=fighter_2)
            identity = {
                "event_ticker": event["event_ticker"], "event_date": event_date,
                "fighter_1": fighter_1, "fighter_2": fighter_2,
                "phrase": phrase,
                "rules_primary": market.get("rules_primary", ""),
            }
            # A replacement fighter or a changed contract invalidates an old fit.
            row = dict(previous.get(ticker) or {})
            if any(row.get(key) != value for key, value in identity.items()):
                row = dict(model_probability=None, probability_source="unavailable", watch=False,
                           status="unavailable", context_note="No matching fight estimate is available.")
            row.update(identity)
            row.update({
                "ticker": ticker, "series_ticker": event.get("series_ticker", ""),
                "event_title": event.get("title", ""),
                "market_status": market.get("status", ""), "market_result": market.get("result", ""),
                "market_close_time": market.get("close_time", ""), "paper_eligible": False,
                "paper_block_reason": "collector_offline",
            })
            rows.append(row)
    payload["kalshi"] = rows
    apply_cloud_model(payload, now_iso)
    payload["kalshi_meta"] = dict(events=events, source="cloud", events_discovered=len(events),
                                  snapshot_timestamp=now_iso, completed_at=now_iso, poll_seconds=MAX_AGE_SECONDS,
                                  fight_model_required=True, paper_enabled=False, authenticated=False)
    rebuild_board(payload)
    payload["fighters"] = complete_fighter_identities(
        payload.get("fighters") or {}, payload.get("tapes") or [], payload.get("trades") or [], rows,
    )
    status = payload.setdefault("live_status", {})
    status.update(state="ready", source="cloud", checked_at=now_iso, refresh_seconds=MAX_AGE_SECONDS,
                  market_count=len(rows), paper_enabled=False, paper_mode="paper", error="")
    payload["generated_at"] = now_iso
    payload["refreshed_by"] = "cloud"
    return payload


def repriced_payload(
    payload: dict, fetch_book: Callable[[str], TopOfBook | None], now_iso: str,
) -> tuple[dict, int]:
    rows = payload.get("kalshi") or []
    updated = 0
    quote_failures = 0
    for row in rows:
        model_p = row.get("model_probability")
        try:
            book = fetch_book(row.get("ticker", ""))
        except Exception:
            book = None
        if book is None:
            quote_failures += 1
        row.update(watch=False, yes_bid=None, yes_ask=None, no_bid=None, no_ask=None,
                   edge=None, yes_edge=None, no_edge=None, spread=None, hurdle=None, side="",
                   side_price=None, gap_blocked=False, ask_change=None, previous_yes_ask=None,
                   block_reason="no_prices", quote_timestamp="", paper_eligible=False)
        if book is None or (book.yes_ask is None and book.no_ask is None):
            continue
        row.update(yes_bid=book.yes_bid, yes_ask=book.yes_ask, no_bid=book.no_bid, no_ask=book.no_ask,
                   quote_timestamp=now_iso, snapshot_timestamp=now_iso, spread=book.spread)
        if book.yes_ask is None or book.no_ask is None:
            continue
        updated += 1
        if model_p is None or row.get("probability_source") != "fight_context_model":
            row.update(block_reason="no_model")
            continue
        fee_buffer = row.get("fee_buffer") or 0.02
        data_buffer = row.get("data_buffer") or 0.0
        edge_cap = row.get("edge_cap") or EDGE_CAP_DEFAULT
        yes_edge = model_p - book.yes_ask
        no_edge = (1.0 - model_p) - book.no_ask
        side, side_price, edge = max(
            [("yes", book.yes_ask, yes_edge), ("no", book.no_ask, no_edge)],
            key=lambda candidate: candidate[2],
        )
        spread = book.spread
        hurdle = None if spread is None else spread + fee_buffer + data_buffer
        watch, block_reason = watch_decision(
            edge=edge,
            hurdle=hurdle,
            side=side,
            model_ready=True,
            require_model=True,
            trusted=bool(row.get("trust_ok", True)),
            edge_cap=edge_cap,
        )
        row.update({
            "hurdle": hurdle,
            "yes_edge": yes_edge,
            "no_edge": no_edge,
            "side": side,
            "side_price": side_price,
            "edge": edge,
            "watch": watch,
            "block_reason": block_reason or "",
            "gap_blocked": block_reason == "big_gap",
        })
    if updated:
        payload["generated_at"] = now_iso
        payload["refreshed_by"] = "cloud"
    status = payload.setdefault("live_status", {})
    status.update(source="cloud", paper_enabled=False, market_count=len(rows), checked_at=now_iso)
    status.update(state="error" if quote_failures else "ready",
                  error=f"Could not refresh {quote_failures} market quote(s)." if quote_failures else "")
    status["quotes_at"] = max((row.get("quote_timestamp") or "" for row in rows), default="")
    meta = payload.setdefault("kalshi_meta", {})
    meta.update(markets_priced=updated, refresh_ok=not quote_failures, snapshot_timestamp=status["quotes_at"],
                errors=[status["error"]] if status["error"] else [])
    rebuild_board(payload)
    return payload, updated


def main() -> int:
    parser = argparse.ArgumentParser(description="Reprice the published site from the cloud.")
    parser.add_argument("--site-dir", required=True, help="checkout of the gh-pages branch")
    args = parser.parse_args()

    data_path = Path(args.site_dir) / "data.js"
    if data_path.is_symlink():
        raise ValueError("unexpected symlink in Pages checkout: data.js")
    payload = load_payload(data_path)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    client = KalshiClient()
    status = payload.setdefault("live_status", {})
    # De-duplicate close-together builds without skipping a scheduled poll
    # simply because the previous job started a minute late.
    if not status.get("error") and is_fresh(status.get("checked_at", ""), now_iso, max_age_seconds=120):
        print("Prices recently checked. Checking schedule independently.")
        previous = payload.get("upcoming_events")
        refresh_schedule(payload, now_iso)
        if previous != payload["upcoming_events"]:
            rebuild_board(payload)
    else:
        try:
            payload = refresh_catalog(payload, client, now_iso)
        except KalshiError as exc:
            print(f"Kalshi discovery unavailable: {exc}", file=sys.stderr)
            status.update(state="error", source="cloud", paper_enabled=False,
                          error="Market discovery failed. Showing saved prices.")
            for row in payload.get("kalshi") or []:
                row.update(watch=False, paper_eligible=False, paper_block_reason="discovery_failed")
            rebuild_board(payload)
        else:
            payload, updated = repriced_payload(payload, client.get_orderbook, now_iso)
            payload["build"] = build_stamp()
            print(f"Repriced {updated} markets.")
    refresh_history(payload, client, now_iso)
    enrich_forecasts(payload, as_of=now_iso)
    validate_payload(payload)
    body = serialize_data_js(payload)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_path.parent, delete=False) as handle:
        handle.write(body)
        temporary = Path(handle.name)
    temporary.replace(data_path)
    if status.get("error") or status.get("schedule_error"):
        print("::warning::An upstream feed is unavailable. Check live_status on the published dashboard.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
