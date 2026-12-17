#!/usr/bin/env python3
"""Refresh live Kalshi UFC mention prices and dashboard data, read-only."""

from __future__ import annotations

import argparse
import csv
import os
import json
import re
import sys
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ufc_mentions.build_dashboard_data import build_payload, build_upcoming_events, write_data, OUT_DEFAULT as DASHBOARD_DATA
from ufc_mentions.kalshi_client import KalshiClient, TopOfBook
from ufc_mentions.fight_series import (
    load_known_series, save_known_series, merge_series,
    discover_series_from_events, is_fight_mention_event,
)
from ufc_mentions.kalshi_context_model import KalshiFightContextModel
from ufc_mentions.kalshi_mentions import (
    TranscriptCorpus,
    event_date_from_ticker,
    fighters_from_market_title,
)
from scripts.live.price_fight import price_market
from ufc_mentions.entry_rules import EDGE_CAP_DEFAULT, load_phrase_trust
from scripts.model.backtest_pl import (
    PRICE_HISTORY,
    load_results_cache,
    pending_result_events,
    read_csv as read_history_csv,
    run_backtest,
)
from scripts.tracking.live_paper import OUT_ROOT_DEFAULT as PAPER_ROOT_DEFAULT
from scripts.tracking.live_paper import entry_block_reason, parse_timestamp, record_live_entries


DATA_DEFAULT = ROOT / "ufc_cleaned_export"
LIVE_DEFAULT = ROOT / "market_data" / "kalshi_live_edges.csv"
HISTORY_DEFAULT = ROOT / "market_data" / "kalshi_price_history.csv"
META_DEFAULT = ROOT / "market_data" / "kalshi_live_meta.json"
SETTLE_ATTEMPT_MARKER = ROOT / "model_outputs" / ".pl_settle_attempt"
SETTLE_MIN_INTERVAL_SECONDS = 30 * 60
COVERAGE_MARKER = ROOT / "model_outputs" / ".coverage_attempt"
COVERAGE_MIN_INTERVAL_SECONDS = 6 * 60 * 60
WALKFORWARD_MARKER = ROOT / "model_outputs" / ".walkforward_attempt"
SERIES_SCAN_MARKER = ROOT / "model_outputs" / ".series_scan_attempt"
SERIES_SCAN_INTERVAL_SECONDS = 30 * 60
WALKFORWARD_MIN_INTERVAL_SECONDS = 3 * 60 * 60
UPCOMING_FETCH_INTERVAL_SECONDS = 3 * 60 * 60
UPCOMING_RETRY_SECONDS = 5 * 60


def cards_needing_settle(
    out_root: Path,
    active_cards: set[str],
    *,
    now: datetime | None = None,
    min_recheck_minutes: float = 15.0,
) -> list[str]:
    """Tracking cards whose outcomes still need a result check.

    A finished card drops out of the live Kalshi feed, so the normal entry
    path never touches it again. This finds cards with unresolved outcomes
    that have not been rechecked recently, so the refresher can keep asking
    Kalshi for results until every entry is settled.
    """
    now = now or datetime.now(timezone.utc)
    due: list[str] = []
    root = Path(out_root)
    if not root.exists():
        return due
    for card_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        card = card_dir.name
        if card in active_cards:
            continue
        outcomes = read_csv(card_dir / "outcomes.csv")
        if not outcomes:
            continue
        unresolved = [
            row for row in outcomes
            if str(row.get("outcome", "")).strip().lower() not in ("yes", "no")
        ]
        if not unresolved:
            continue
        last_checked = max((str(row.get("checked_at", "")) for row in outcomes), default="")
        if last_checked:
            try:
                checked_at = datetime.fromisoformat(last_checked)
                if (now - checked_at).total_seconds() < min_recheck_minutes * 60:
                    continue
            except ValueError:
                pass
        due.append(card)
    return due


def settle_finished_paper_cards(
    client: KalshiClient,
    *,
    out_root: Path = PAPER_ROOT_DEFAULT,
    active_cards: set[str],
    verbose: bool = False,
) -> None:
    for card in cards_needing_settle(Path(out_root), active_cards):
        try:
            result = record_live_entries(
                [],
                card=card,
                out_root=Path(out_root),
                client=client,
                allow_entries=False,
            )
            if verbose:
                print(
                    f"  settled outcomes for {card}: "
                    f"{result.get('resolved', 0)} resolved, {result.get('pending', 0)} pending",
                    flush=True,
                )
        except Exception as exc:
            if verbose:
                print(f"  outcome check failed for {card}: {exc}", flush=True)


def paper_card_groups(paper_card: str, rows: list[dict]) -> list[tuple[str, list[dict]]]:
    """Split rows into (card name, rows) groups for the paper tracker.

    With an explicit card name, everything goes into that one card. With
    "auto", each fight-event date becomes its own card (ufc_card_YYYY-MM-DD),
    so an always-on server tracks every card without anyone naming it.
    """
    if paper_card.strip().lower() != "auto":
        return [(paper_card, rows)] if rows else []
    by_date: dict[str, list[dict]] = {}
    for row in rows:
        event_date = str(row.get("event_date", "")).strip()
        if not event_date:
            continue
        by_date.setdefault(event_date, []).append(row)
    return [(f"ufc_card_{event_date}", group) for event_date, group in sorted(by_date.items())]


def combine_paper_results(paper_card: str, results: list[dict]) -> dict | None:
    """Merge per-card tracker results into the single summary the meta expects."""
    if not results:
        return None
    if len(results) == 1 and paper_card.strip().lower() != "auto":
        return results[0]
    combined = dict(results[0])
    for key in ("new_entries", "total_entries", "resolved", "pending", "open"):
        combined[key] = sum(int(result.get(key) or 0) for result in results)
    combined["card"] = ", ".join(str(result.get("card", "")) for result in results)
    combined["path"] = "; ".join(str(result.get("path", "")) for result in results)
    return combined


def maybe_settle_money_backtest(*, now: float | None = None) -> str:
    """Fold finished cards into the money backtest without being asked.

    Runs only when a past-dated event still has markets with no known result,
    and at most once every SETTLE_MIN_INTERVAL_SECONDS so the poll loop stays
    cheap. Read-only, like everything else here.
    """
    now = time.time() if now is None else now
    history = read_history_csv(PRICE_HISTORY)
    if not history:
        return "no price history yet"
    today = datetime.now(timezone.utc).date().isoformat()
    pending = pending_result_events(history, load_results_cache(), today)
    if not pending:
        return "nothing new to settle"
    if SETTLE_ATTEMPT_MARKER.exists():
        age = now - SETTLE_ATTEMPT_MARKER.stat().st_mtime
        if age < SETTLE_MIN_INTERVAL_SECONDS:
            return f"waiting to retry ({int((SETTLE_MIN_INTERVAL_SECONDS - age) // 60)}m)"
    SETTLE_ATTEMPT_MARKER.parent.mkdir(parents=True, exist_ok=True)
    SETTLE_ATTEMPT_MARKER.touch()
    summary = run_backtest(offline=False, quiet=True)
    try:
        from scripts.model.build_results_labels import build as build_labels
        build_labels(offline=False, quiet=True)
    except Exception:
        pass  # labels are a byproduct; never break the refresh
    try:
        from scripts.model.calibration_report import build as build_calibration_report
        import json as _json

        report = build_calibration_report()
        out = ROOT / "model_outputs" / "calibration_report.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass  # the calibration readout is a byproduct too
    official = summary.get("official") or {}
    return (
        f"settled {summary.get('markets_with_results', 0)} markets "
        f"through {summary.get('latest_settled_event_date') or '?'}; "
        f"paper trades now {official.get('trades', 0)}"
    )

def maybe_check_coverage(*, now: float | None = None) -> str:
    """Audit our snapshots against Kalshi's own event list.

    Cheap and read-only, but it needs the network, so it is throttled and
    never allowed to interrupt a refresh."""
    now = time.time() if now is None else now
    if COVERAGE_MARKER.exists():
        age = now - COVERAGE_MARKER.stat().st_mtime
        if age < COVERAGE_MIN_INTERVAL_SECONDS:
            return "coverage checked recently"
    try:
        from scripts.live.coverage_report import build as build_coverage_report

        COVERAGE_MARKER.parent.mkdir(parents=True, exist_ok=True)
        COVERAGE_MARKER.touch()
        report = build_coverage_report()
        out = ROOT / "model_outputs" / "coverage_report.json"
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        return f"coverage check skipped: {exc}"
    if report.get("cards_missed"):
        return f"COVERAGE GAP: {', '.join(report.get('missed_dates') or [])}"
    return f"coverage clean ({report.get('cards_recorded', 0)} cards)"


def cards_missing_from_walkforward() -> list[str]:
    """Detect new cards, revised settlements and interrupted training runs."""
    import pandas as pd
    from scripts.model.walkforward_update import LABEL_FIELDS, eligible_labels, up_to_date

    labels = ROOT / "data" / "processed" / "kalshi_results_labels.csv"
    if not labels.exists():
        return []
    rows = read_csv(labels)
    if not rows:
        return []
    # Older outcome-only files can be checked by date but have no fighter
    # metadata for an exact comparison against the model's training labels.
    usable = eligible_labels(pd.DataFrame(rows)) if set(LABEL_FIELDS) <= rows[0].keys() else None
    settled = (set(usable["event_date"]) if usable is not None else
               {row["event_date"].strip() for row in rows if row.get("event_date")})
    if len(settled) < 2:
        return []
    report = ROOT / "model_outputs" / "walkforward_report.json"
    scored: set[str] = set()
    if report.exists():
        try:
            scored = set(json.loads(report.read_text(encoding="utf-8")).get("cards") or [])
        except Exception:
            scored = set()
    if settled - scored:
        return sorted(settled - scored)
    if usable is not None and not up_to_date(usable):
        return sorted(settled)
    return []


def maybe_retrain_walkforward(*, now: float | None = None) -> str:
    """Re-run the walk-forward gate whenever a settled card is missing from it.

    This is a self-healing check rather than a one-shot hook: the run takes
    minutes, so a sleep or a restart can kill it, and firing once on settle
    meant a card could sit unscored indefinitely."""
    now = time.time() if now is None else now
    try:
        missing = cards_missing_from_walkforward()
    except (OSError, ValueError, csv.Error) as exc:
        return f"walk-forward label check failed: {exc}"
    if not missing:
        return "walk-forward up to date"
    if WALKFORWARD_MARKER.exists():
        age = now - WALKFORWARD_MARKER.stat().st_mtime
        if age < WALKFORWARD_MIN_INTERVAL_SECONDS:
            return f"retrain waiting ({int((WALKFORWARD_MIN_INTERVAL_SECONDS - age) // 60)}m)"
    try:
        import subprocess

        WALKFORWARD_MARKER.parent.mkdir(parents=True, exist_ok=True)
        WALKFORWARD_MARKER.touch()
        log = open(ROOT / "model_outputs" / "walkforward.log", "a")
        subprocess.Popen(
            # -u so progress reaches the log even if the run is cut short
            [sys.executable, "-u", str(ROOT / "scripts" / "model" / "walkforward_update.py")],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except Exception as exc:
        return f"retrain could not start: {exc}"
    return f"retrain started for {', '.join(missing)}"


def maybe_fetch_upcoming(*, now: float | None = None) -> str:
    from scripts.data.fetch_upcoming_events import OUT_DEFAULT as UPCOMING_OUT, refresh as refresh_upcoming

    now = time.time() if now is None else now
    # The published snapshot may change every minute even if the schedule
    # hasn't refreshed for weeks. Only a successful, dated cache counts.
    try:
        cached = json.loads(UPCOMING_OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}
    if isinstance(cached, dict) and cached.get("events"):
        fetched = parse_timestamp(cached.get("fetched_at"))
        interval = UPCOMING_RETRY_SECONDS if cached.get("warnings") else UPCOMING_FETCH_INTERVAL_SECONDS
        if fetched and 0 <= now - fetched.timestamp() < interval:
            return "waiting"
    # Keep reporting the failure on each quote tick without hitting UFC
    # every 30 seconds. A failed check must never renew the schedule.
    retry = UPCOMING_OUT.with_suffix(".retry")
    if retry.exists() and 0 <= now - retry.stat().st_mtime < UPCOMING_RETRY_SECONDS:
        raise RuntimeError("Upcoming schedule unavailable, retrying within five minutes.")
    try:
        result = refresh_upcoming(UPCOMING_OUT, raise_on_error=True)
    except Exception as exc:
        retry.parent.mkdir(parents=True, exist_ok=True)
        retry.touch()
        raise RuntimeError(f"Upcoming schedule fetch failed: {exc}") from exc
    retry.unlink(missing_ok=True)
    return result


def schedule_is_current(event: dict, now: datetime) -> bool:
    fetched = parse_timestamp(event.get("fetched_at"))
    return fetched is not None and 0 <= (now - fetched).total_seconds() <= UPCOMING_FETCH_INTERVAL_SECONDS


FIELDS = [
    "snapshot_timestamp", "quote_timestamp", "entry_deadline", "entry_deadline_source",
    "paper_eligible", "paper_block_reason", "series_ticker", "event_ticker", "event_date",
    "event_title", "fighter_1", "fighter_2", "ticker", "phrase", "forms",
    "rules_primary", "market_status", "market_result", "market_expiration_value",
    "market_close_time", "model_probability", "history_probability", "probability_source",
    "context_probability", "context_status", "context_note", "context_profile",
    "context_training_rows", "context_validation_rows", "context_positive_rate",
    "context_validation_log_loss", "context_base_log_loss",
    "context_log_loss_improvement", "context_best_c", "context_calibrated",
    "context_row_source", "league_rate", "league_hits",
    "league_fights", "fighter_rate", "fighter_hits", "fighter_fights",
    "word_type", "prior_strength", "confidence_ok", "confidence_note",
    "yes_bid", "yes_ask", "no_bid", "no_ask", "spread", "fee_buffer",
    "data_risk", "data_buffer", "hurdle", "yes_edge", "no_edge", "side", "side_price", "edge",
    "edge_cap", "gap_blocked", "trust_ok", "trust_note", "block_reason",
    "watch", "validation_status",
    "previous_yes_ask", "ask_change", "status", "error",
]

HISTORY_FIELDS = [
    "snapshot_timestamp", "event_ticker", "ticker", "phrase", "yes_bid",
    "yes_ask", "no_bid", "no_ask", "spread", "model_probability",
    "history_probability", "probability_source",
    "context_status", "market_status", "market_result", "market_expiration_value",
    "yes_edge", "no_edge", "side", "side_price", "edge",
    "edge_cap", "gap_blocked", "trust_ok",
    "data_risk", "data_buffer", "hurdle", "watch",
    "entry_deadline", "entry_deadline_source",
]


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def write_csv(path: Path, rows: Iterable[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    temporary.replace(path)


def append_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    if exists:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            existing_fields = next(csv.reader(fh), [])
        # Keep extra columns in local recordings and stream large histories
        # through the same atomic replacement used for the current board.
        fields = [*fields, *(name for name in existing_fields if name not in fields)]
        if existing_fields != fields:
            with path.open(newline="", encoding="utf-8-sig") as old:
                write_csv(path, csv.DictReader(old), fields)
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if not exists:
            writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})


def value(value: object) -> str:
    return "" if value is None else f"{float(value):.8f}"


def bool_text(value: bool) -> str:
    return "yes" if value else "no"


def event_fighters(event: dict) -> tuple[str, str]:
    title = event.get("sub_title") or event.get("title") or ""
    try:
        return fighters_from_market_title(title)
    except Exception:
        match = re.search(r"^(.+?)\s+vs\.?\s+(.+?)\s+(?:UFC\s+)?Fight\b", title, re.IGNORECASE)
        if match:
            return match.group(1).strip(), match.group(2).strip()
        return "", ""


def event_metadata(event: dict, rows: list[dict], *, error: str = "") -> dict:
    event_ticker = event.get("event_ticker", "")
    fighter_1, fighter_2 = event_fighters(event)
    if rows:
        fighter_1 = rows[0].get("fighter_1") or fighter_1
        fighter_2 = rows[0].get("fighter_2") or fighter_2
    return {
        "event_ticker": event_ticker,
        "series_ticker": event.get("series_ticker", "KXFIGHTMENTION"),
        "event_date": event_date_from_ticker(event_ticker) or "",
        "title": event.get("title", ""),
        "sub_title": event.get("sub_title", ""),
        "fighter_1": fighter_1,
        "fighter_2": fighter_2,
        "category": event.get("category", ""),
        "available_on_brokers": bool_text(bool(event.get("available_on_brokers"))),
        "last_updated_ts": event.get("last_updated_ts", ""),
        "market_rows": len(rows),
        "priced_rows": sum(bool(row.get("yes_ask")) for row in rows),
        "watch_rows": sum(row.get("watch") == "yes" for row in rows),
        "error": error,
    }


def event_snapshot(
    client: KalshiClient,
    corpus: TranscriptCorpus,
    event: dict,
    *,
    fee_buffer: float,
    min_fighter_fights: int,
    low_data_buffer: float = 0.10,
    snapshot_timestamp: str,
    context_model: KalshiFightContextModel | None = None,
    require_context_model: bool = False,
    edge_cap: float = EDGE_CAP_DEFAULT,
    phrase_trust_map: dict | None = None,
) -> list[dict]:
    event_ticker = event.get("event_ticker", "")
    markets = client.get_markets(event_ticker=event_ticker)
    if not markets:
        return []
    title = event.get("title") or markets[0].get("title", "")
    fighter_1, fighter_2 = fighters_from_market_title(markets[0].get("title", title))
    event_date = event_date_from_ticker(event_ticker) or ""
    rows = []
    for market in markets:
        phrase = str((market.get("custom_strike") or {}).get("Word") or market.get("yes_sub_title") or "")
        book = TopOfBook(None, None, None, None)
        quote_timestamp = ""
        try:
            book = client.get_orderbook(market["ticker"])
            quote_timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            priced = price_market(
                market,
                book,
                corpus,
                fighter_1,
                fighter_2,
                cutoff_date=event_date or None,
                fee_buffer=fee_buffer,
                min_fighter_fights=min_fighter_fights,
                low_data_buffer=low_data_buffer,
                context_model=context_model,
                require_context_model=require_context_model,
                edge_cap=edge_cap,
                phrase_trust_map=phrase_trust_map,
            )
        except Exception as exc:
            rows.append({
                "snapshot_timestamp": snapshot_timestamp,
                "quote_timestamp": quote_timestamp,
                "series_ticker": event.get("series_ticker", "KXFIGHTMENTION"),
                "event_ticker": event_ticker,
                "event_date": event_date,
                "event_title": title,
                "fighter_1": fighter_1,
                "fighter_2": fighter_2,
                "ticker": market.get("ticker", ""),
                "phrase": phrase,
                "forms": phrase,
                "rules_primary": market.get("rules_primary", ""),
                "market_status": market.get("status", ""),
                "market_result": market.get("result", ""),
                "market_expiration_value": market.get("expiration_value", ""),
                "market_close_time": market.get("close_time", ""),
                "yes_bid": value(book.yes_bid),
                "yes_ask": value(book.yes_ask),
                "no_bid": value(book.no_bid),
                "no_ask": value(book.no_ask),
                "spread": value(book.spread),
                "fee_buffer": value(fee_buffer),
                "data_risk": bool_text(False),
                "data_buffer": value(0),
                "watch": bool_text(False),
                "validation_status": "unvalidated",
                "probability_source": "unavailable",
                "status": "error",
                "error": str(exc),
            })
            continue
        if priced is None:
            continue
        estimate = priced.estimate
        rows.append({
            "snapshot_timestamp": snapshot_timestamp,
            "quote_timestamp": quote_timestamp,
            "series_ticker": event.get("series_ticker", "KXFIGHTMENTION"),
            "event_ticker": event_ticker,
            "event_date": event_date,
            "event_title": title,
            "fighter_1": fighter_1,
            "fighter_2": fighter_2,
            "ticker": priced.ticker,
            "phrase": priced.label,
            "forms": " | ".join(priced.forms),
            "rules_primary": priced.rules,
            "market_status": market.get("status", ""),
            "market_result": market.get("result", ""),
            "market_expiration_value": market.get("expiration_value", ""),
            "market_close_time": market.get("close_time", ""),
            "model_probability": value(estimate.probability),
            "history_probability": value(estimate.history_probability),
            "probability_source": estimate.probability_source,
            "context_probability": value(estimate.context_probability),
            "context_status": estimate.context_status,
            "context_note": estimate.context_note,
            "context_profile": estimate.context_profile,
            "context_training_rows": estimate.context_training_rows,
            "context_validation_rows": estimate.context_validation_rows,
            "context_positive_rate": value(estimate.context_positive_rate),
            "context_validation_log_loss": value(estimate.context_validation_log_loss),
            "context_base_log_loss": value(estimate.context_base_log_loss),
            "context_log_loss_improvement": value(estimate.context_log_loss_improvement),
            "context_best_c": estimate.context_best_c,
            "context_calibrated": bool_text(estimate.context_calibrated),
            "context_row_source": estimate.context_row_source,
            "league_rate": value(estimate.league_rate),
            "league_hits": estimate.league_hits,
            "league_fights": estimate.league_fights,
            "fighter_rate": value(estimate.fighter_rate),
            "fighter_hits": estimate.fighter_hits,
            "fighter_fights": estimate.fighter_fights,
            "word_type": estimate.word_type,
            "prior_strength": "" if estimate.prior_strength is None else value(estimate.prior_strength),
            "confidence_ok": bool_text(estimate.confidence_ok),
            "confidence_note": estimate.confidence_note,
            "yes_bid": value(book.yes_bid),
            "yes_ask": value(book.yes_ask),
            "no_bid": value(book.no_bid),
            "no_ask": value(book.no_ask),
            "spread": value(book.spread),
            "fee_buffer": value(fee_buffer),
            "data_risk": bool_text(priced.data_risk),
            "data_buffer": value(priced.data_buffer),
            "hurdle": value(priced.hurdle),
            "yes_edge": value(priced.yes_edge),
            "no_edge": value(priced.no_edge),
            "side": priced.side,
            "side_price": value(priced.side_price),
            "edge": value(priced.edge),
            "edge_cap": value(priced.edge_cap),
            "gap_blocked": bool_text(priced.gap_blocked),
            "trust_ok": bool_text(priced.trust_ok),
            "trust_note": priced.trust_note,
            "block_reason": priced.block_reason,
            "watch": bool_text(priced.watch),
            "validation_status": priced.validation_status,
            "status": "ok",
            "error": "",
        })
    return rows


def add_price_changes(rows: list[dict], previous: list[dict]) -> None:
    previous_by_ticker = {row.get("ticker"): row for row in previous}
    for row in rows:
        old = previous_by_ticker.get(row.get("ticker"), {})
        prior = old.get("yes_ask", "")
        row["previous_yes_ask"] = prior
        try:
            row["ask_change"] = value(float(row["yes_ask"]) - float(prior))
        except (KeyError, TypeError, ValueError):
            row["ask_change"] = ""


def discover_open_fight_events(client: KalshiClient, *, configured_series: str, verbose: bool = False,
                               now: float | None = None) -> list[dict]:
    """Open UFC mention events across every series we know about.

    Polls each known series every cycle (cheap and targeted). On a throttle it
    also scans all open events for the mention pattern, so if Kalshi relists
    under a new series ticker the recorder finds it on its own and remembers the
    new name. Kalshi has restructured this series before, so a single hardcoded
    ticker was a standing risk of going silently blind."""
    now = time.time() if now is None else now
    known = merge_series([configured_series], load_known_series())

    due = True
    if SERIES_SCAN_MARKER.exists():
        due = (now - SERIES_SCAN_MARKER.stat().st_mtime) >= SERIES_SCAN_INTERVAL_SECONDS
    if due:
        try:
            discovered = discover_series_from_events(client.scan_events(status="open", require_complete=True))
            SERIES_SCAN_MARKER.parent.mkdir(parents=True, exist_ok=True)
            SERIES_SCAN_MARKER.touch()
            fresh = [s for s in discovered if s not in known]
            if fresh:
                known = merge_series(known, discovered)
                save_known_series(known)
                if verbose:
                    print(f"  discovered new fight series: {', '.join(fresh)}", flush=True)
        except Exception as exc:
            raise RuntimeError(f"Kalshi discovery failed: {exc}") from exc

    events: list[dict] = []
    seen: set[str] = set()
    for series in known:
        try:
            found = client.get_events(series_ticker=series, status="open")
        except Exception as exc:
            raise RuntimeError(f"Kalshi series {series} poll failed: {exc}") from exc
        for event in found:
            ticker = str(event.get("event_ticker") or "")
            event.setdefault("series_ticker", series)
            if ticker and ticker not in seen and is_fight_mention_event(event):
                seen.add(ticker)
                events.append(event)
    return events


def refresh_once(
    client: KalshiClient,
    corpus: TranscriptCorpus,
    *,
    series_ticker: str,
    event_ticker: str | None,
    exclude_event_tickers: set[str] | None = None,
    fee_buffer: float,
    min_fighter_fights: int,
    low_data_buffer: float = 0.10,
    poll_seconds: float,
    context_model: KalshiFightContextModel | None = None,
    require_context_model: bool = True,
    verbose: bool = False,
    live_path: Path = LIVE_DEFAULT,
    history_path: Path = HISTORY_DEFAULT,
    meta_path: Path = META_DEFAULT,
    paper_card: str | None = None,
    paper_out_root: Path = PAPER_ROOT_DEFAULT,
    paper_contracts: float = 1.0,
    paper_settle_only: bool = False,
) -> list[dict]:
    snapshot_timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    errors = []
    schedule_failed = False
    try:
        upcoming_note = maybe_fetch_upcoming()
    except Exception as exc:
        upcoming_note = str(exc)
        errors.append(upcoming_note)
        schedule_failed = True
    if verbose and "saved" in upcoming_note:
        print(f"  upcoming events: {upcoming_note}", flush=True)
    schedule = {event["date"]: event for event in build_upcoming_events()}
    if event_ticker:
        events = [{
            "event_ticker": event_ticker,
            "series_ticker": series_ticker,
            "title": "",
        }]
    else:
        events = discover_open_fight_events(client, configured_series=series_ticker, verbose=verbose)
        excluded = {ticker.upper() for ticker in (exclude_event_tickers or set())}
        if excluded:
            events = [
                event for event in events
                if str(event.get("event_ticker") or "").upper() not in excluded
            ]

    if verbose:
        print(f"Found {len(events)} open Kalshi fight event(s). Pricing phrases now...", flush=True)

    rows = []
    event_rows_for_meta = []
    phrase_trust_map = load_phrase_trust()
    for index, event in enumerate(events, start=1):
        event_name = event.get("title") or event.get("event_ticker") or "fight"
        if verbose:
            print(f"  {index}/{len(events)} {event_name}", flush=True)
        try:
            event_rows = event_snapshot(
                client,
                corpus,
                event,
                context_model=context_model,
                require_context_model=require_context_model,
                fee_buffer=fee_buffer,
                min_fighter_fights=min_fighter_fights,
                low_data_buffer=low_data_buffer,
                snapshot_timestamp=snapshot_timestamp,
                phrase_trust_map=phrase_trust_map,
            )
            rows.extend(event_rows)
            errors.extend(f"{row.get('ticker', '')}: {row.get('error') or 'market refresh failed'}"
                          for row in event_rows if row.get("status") == "error")
            event_rows_for_meta.append(event_metadata(event, event_rows))
        except Exception as exc:
            errors.append(f"{event.get('event_ticker', '')}: {exc}")
            event_rows_for_meta.append(event_metadata(event, [], error=str(exc)))
            if verbose:
                print(f"    skipped: {exc}", flush=True)

    checked_at = datetime.now(timezone.utc)
    for row in rows:
        scheduled = schedule.get(row.get("event_date"), {})
        if schedule_failed or not schedule_is_current(scheduled, checked_at):
            scheduled = {}
        row["entry_deadline"] = scheduled.get("entry_deadline", "")
        row["entry_deadline_source"] = scheduled.get("entry_deadline_source", "")
        blocker = entry_block_reason(row, checked_at)
        row["paper_eligible"] = bool_text(not errors and not blocker and row.get("watch") == "yes")
        row["paper_block_reason"] = blocker or ("refresh_error" if errors else "" if row.get("watch") == "yes" else "no_model_edge")
    rows.sort(key=lambda row: (
        row.get("watch") != "yes",
        -(float(row.get("edge") or -999)),
        row.get("event_date", ""),
        row.get("phrase", ""),
    ))
    previous = read_csv(live_path)
    add_price_changes(rows, previous)
    # A total fetch failure must not erase a good board: an empty result while
    # rows sit on disk means the API hiccuped, not that every market closed.
    kept_previous = False
    if not rows and previous and errors:
        kept_previous = True
        if verbose:
            print("  kept the last board: this refresh returned no rows", flush=True)
    else:
        write_csv(live_path, rows, FIELDS)
        append_csv(history_path, rows, HISTORY_FIELDS)
    paper_tracking = None
    if paper_card:
        card_groups = paper_card_groups(paper_card, rows)
        results = []
        for card_name, card_rows in card_groups:
            results.append(record_live_entries(
                card_rows,
                card=card_name,
                out_root=paper_out_root,
                contracts=paper_contracts,
                client=client,
                allow_entries=not paper_settle_only and not errors,
            ))
        paper_tracking = combine_paper_results(paper_card, results)
        # Finished cards leave the live feed; keep checking their results
        # until every entry has settled.
        settle_finished_paper_cards(
            client,
            out_root=paper_out_root,
            active_cards={name for name, _rows in card_groups},
            verbose=verbose,
        )
        if verbose and paper_tracking:
            print(
                "  paper tracker: "
                f"{paper_tracking['new_entries']} new, "
                f"{paper_tracking['total_entries']} total "
                f"({paper_tracking['path']})",
                flush=True,
            )

    meta = {
        "snapshot_timestamp": snapshot_timestamp,
        "series_ticker": series_ticker,
        "poll_seconds": poll_seconds,
        "events_discovered": len(events),
        "events": event_rows_for_meta,
        "excluded_event_tickers": sorted(exclude_event_tickers or []),
        "markets_priced": len(rows),
        "watch_rows": sum(row.get("watch") == "yes" for row in rows),
        "low_data_buffer": low_data_buffer,
        "fight_model_required": require_context_model,
        "authenticated": client.authenticated,
        "paper_tracking": paper_tracking,
        "errors": errors,
        "kept_previous_board": kept_previous,
        "refresh_ok": not errors,
        "source": "local",
        "paper_enabled": bool(paper_card and not paper_settle_only and not errors),
        "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    # Live paper settlement stays separate from historical P/L and model training.
    try:
        coverage_note = maybe_check_coverage()
        if verbose and ("GAP" in coverage_note or "clean" in coverage_note):
            print(f"  coverage: {coverage_note}", flush=True)
    except Exception as exc:
        if verbose:
            print(f"  coverage skipped: {exc}", flush=True)

    payload = build_payload()
    write_data(DASHBOARD_DATA, payload)

    # Push the public snapshot when sharing is turned on (UFC_PUBLISH=1).
    # Publishes every minute while a listed card is on today's date.
    if os.environ.get("UFC_PUBLISH") == "1":
        try:
            from scripts.live.publish_site import publish, publish_due, publish_interval_seconds
            # Card dates are local calendar dates, so compare against the
            # local date — UTC rolls over mid-card and drops the fast cadence.
            today = datetime.now().date().isoformat()
            live_dates = sorted({str(row.get("event_date", "")) for row in rows if row.get("event_date")})
            if publish_due(interval_seconds=publish_interval_seconds(today, live_dates)):
                note = publish(quiet=True)
                if verbose:
                    print(f"  site: {note}", flush=True)
        except Exception as exc:
            if verbose:
                print(f"  site publish skipped: {exc}", flush=True)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Continuously refresh the read-only Kalshi dashboard feed.")
    parser.add_argument("--series", default="KXFIGHTMENTION")
    parser.add_argument("--event-ticker", help="restrict refresh to one event")
    parser.add_argument(
        "--exclude-event-ticker",
        action="append",
        default=[],
        help="skip an event, useful after a fight has started; can be repeated",
    )
    parser.add_argument("--data-dir", default=str(DATA_DEFAULT))
    parser.add_argument("--fee-buffer-cents", type=float, default=2.0)
    parser.add_argument("--low-data-buffer-cents", type=float, default=10.0)
    parser.add_argument("--min-fighter-fights", type=int, default=15)
    parser.add_argument("--no-fight-model", action="store_true", help="use simple history only")
    parser.add_argument("--paper-card", help="record one paper entry the first time a market becomes WATCH")
    parser.add_argument("--paper-contracts", type=float, default=1.0, help="paper contracts per live entry")
    parser.add_argument("--paper-out-root", default=str(PAPER_ROOT_DEFAULT), help="where paper tracking files are written")
    parser.add_argument("--paper-settle-only", action="store_true", help="update paper outcomes without adding new entries")
    parser.add_argument("--poll-seconds", type=float, default=0, help="0 refreshes once")
    parser.add_argument("--iterations", type=int, default=0, help="0 polls until interrupted")
    args = parser.parse_args()

    client = KalshiClient()
    print(f"Loading transcript corpus from {args.data_dir} ...")
    corpus = TranscriptCorpus.load(args.data_dir)
    print(f"Loaded {len(corpus.fights)} valid fights. Kalshi access: {'authenticated' if client.authenticated else 'public read'}.")
    print("READ-ONLY: this process cannot place trades.\n")
    context_model = None
    if not args.no_fight_model:
        print("Loading fight-level phrase model ...")
        context_model = KalshiFightContextModel.load(corpus)
        print("Live rows will use fight-specific model probabilities when available.\n")

    iteration = 0
    while True:
        iteration += 1
        try:
            rows = refresh_once(
                client,
                corpus,
                context_model=context_model,
                require_context_model=not args.no_fight_model,
                series_ticker=args.series,
                event_ticker=args.event_ticker,
                exclude_event_tickers={ticker.upper() for ticker in args.exclude_event_ticker},
                fee_buffer=args.fee_buffer_cents / 100.0,
                low_data_buffer=args.low_data_buffer_cents / 100.0,
                min_fighter_fights=args.min_fighter_fights,
                poll_seconds=args.poll_seconds,
                paper_card=args.paper_card,
                paper_out_root=Path(args.paper_out_root),
                paper_contracts=args.paper_contracts,
                paper_settle_only=args.paper_settle_only,
                verbose=True,
            )
            print(
                f"Refreshed {len({row.get('event_ticker') for row in rows})} fights, "
                f"{len(rows)} phrase markets, {sum(row.get('watch') == 'yes' for row in rows)} watch rows."
            )
        except Exception as exc:
            print(f"Refresh failed; previous dashboard snapshot was preserved: {exc}")
        if args.poll_seconds <= 0 or (args.iterations and iteration >= args.iterations):
            break
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
