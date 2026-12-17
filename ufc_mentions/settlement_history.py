"""Public Kalshi settlement counts, grouped by card date and exact contract wording."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from .fight_series import has_ufc_source
from .kalshi_mentions import RuleParseError, event_date_from_ticker, phrase_forms_from_rules

if TYPE_CHECKING:
    from .kalshi_client import KalshiClient

HISTORY = Path(__file__).resolve().parents[1] / "data" / "settlement_history.json"
SERIES = "KXFIGHTMENTION"


def _snapshot(payload: dict | None) -> dict:
    if payload and payload.get("settlement_history", {}).get("cards"):
        return payload["settlement_history"]
    return json.loads(HISTORY.read_text(encoding="utf-8"))


def load_history(payload: dict | None = None) -> list[dict]:
    """Rows become usable only after the last settlement for that card date."""
    return [
        {"date": day, "available_at": card["available_at"], "phrase": phrase, "yes": yes, "n": n}
        for day, card in _snapshot(payload)["cards"].items()
        for phrase, (yes, n) in card["counts"].items()
    ]


def excluded_events(payload: dict | None = None) -> frozenset[str]:
    return frozenset(_snapshot(payload)["excluded_events"])


def _timestamp(stamp: str) -> datetime:
    dt = datetime.fromisoformat(stamp)
    if dt.tzinfo is None:
        raise ValueError("Naive settlement timestamp")
    return dt.astimezone(timezone.utc)


def aggregate(events: list[dict], markets: list[dict]) -> dict:
    """Require affirmative UFC evidence, complete settlements and consistent rules."""
    verified = {
        event["event_ticker"] for event in events
        if event.get("series_ticker") == SERIES and has_ufc_source(event)
    }
    fights = defaultdict(dict)
    for market in markets:
        event = market.get("event_ticker")
        ticker = market.get("ticker") or ""
        if event not in verified or not ticker.startswith(event + "-"):
            continue
        # Never count the same contract twice across live and archived pages.
        previous = fights[event].get(ticker)
        if previous and previous.get("status") == "finalized":
            if market.get("status") == "finalized" and previous.get("result") != market.get("result"):
                raise ValueError(f"Conflicting settlement for {ticker}")
            continue
        fights[event][ticker] = market

    cards = {}
    excluded = []
    for event, by_ticker in fights.items():
        day = event_date_from_ticker(event)
        rows = by_ticker.values()
        if not day or any(r.get("status") != "finalized" or r.get("result") not in ("yes", "no") for r in rows):
            continue
        try:
            settled = max(_timestamp(r.get("settlement_ts") or "") for r in rows)
        except ValueError:
            continue
        words = {}
        for row in rows:
            label = str((row.get("custom_strike") or {}).get("Word") or row.get("yes_sub_title") or "")
            if label.strip().casefold() == "event does not qualify" or row["ticker"].endswith("-NQE"):
                if row["result"] == "yes":
                    excluded.append(event)
                    words.clear()
                    break
                continue
            try:
                phrase = " / ".join(phrase_forms_from_rules(row))
            except RuleParseError:
                continue
            if phrase in words:
                raise ValueError(f"Ambiguous repeated phrase in {event}")
            words[phrase] = int(row["result"] == "yes")
        if not words:
            continue
        card = cards.setdefault(day, {"available_at": "", "fights": 0, "counts": {}})
        card["available_at"] = max(card["available_at"], settled.isoformat(timespec="microseconds"))
        card["fights"] += 1
        for phrase, said in words.items():
            pair = card["counts"].setdefault(phrase, [0, 0])
            pair[0] += said
            pair[1] += 1
    return {"cards": cards, "excluded_events": sorted(excluded)}


def _pages(client: KalshiClient, path: str, key: str, limit: int) -> list[dict]:
    rows, seen = [], set()
    cursor = None
    for _ in range(100):
        page = client.get("/trade-api/v2/" + path, {
            "series_ticker": SERIES, "limit": limit, "cursor": cursor,
        })
        if not isinstance(page.get(key), list):
            raise ValueError(f"Invalid Kalshi {path} response")
        rows.extend(page[key])
        cursor = page.get("cursor")
        if not cursor:
            return rows
        if cursor in seen:
            raise ValueError(f"Repeated cursor on Kalshi {path}")
        seen.add(cursor)
    raise ValueError(f"Excessive pagination on Kalshi {path}")


def download_history(client: KalshiClient) -> dict:
    """Kalshi moves older contracts out of the regular markets endpoint."""
    events = _pages(client, "events", "events", 200)
    markets = _pages(client, "historical/markets", "markets", 1000)
    markets.extend(_pages(client, "markets", "markets", 1000))
    history = aggregate(events, markets)
    if not history["cards"]:
        raise ValueError("No usable UFC settlements")
    return history


def _verify_coverage(previous: dict, candidate: dict) -> None:
    """A partial API result must not silently remove earlier observations."""
    if not set(previous["excluded_events"]).issubset(candidate["excluded_events"]):
        raise ValueError("Missing known event exclusion")
    for day, old in previous["cards"].items():
        new = candidate["cards"].get(day, {})
        if old["fights"] > new.get("fights", 0) or any(
            n > new.get("counts", {}).get(phrase, [0, 0])[1]
            for phrase, (_, n) in old["counts"].items()
        ):
            raise ValueError(f"Lost settlement coverage on {day}")


def refresh_history(payload: dict, client: KalshiClient, now_iso: str) -> None:
    """Once a day, refresh in the published snapshot only. Keep the last good history on failure."""
    if not callable(getattr(client, "get", None)):
        return
    try:
        previous = _snapshot(payload)
        if previous.get("checked_at"):
            age = (_timestamp(now_iso) - _timestamp(previous["checked_at"])).total_seconds()
            if 0 <= age < 86400:
                return
        candidate = download_history(client)
        _verify_coverage(previous, candidate)
        payload["settlement_history"] = {**candidate, "checked_at": now_iso}
    except Exception as exc:
        # This optional endpoint should never take down the live quote feed.
        print(f"Settlement update unavailable ({type(exc).__name__}). Retaining prior counts.")


def main() -> None:
    """Explicitly rebuild the compact input snapshot from public market data."""
    from .kalshi_client import KalshiClient

    new = download_history(KalshiClient())
    if HISTORY.exists():
        _verify_coverage(_snapshot(None), new)
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps(new, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                       encoding="utf-8")
    print(f"Saved {sum(row['n'] for row in load_history())} settlements on {len(new['cards'])} dates.")


if __name__ == "__main__":
    main()
