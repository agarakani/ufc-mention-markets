"""Research forecasts from earlier settled phrase contracts. No entry logic."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timezone

from .kalshi_mentions import RuleParseError, phrase_forms_from_rules

# Fixed heuristics, not fitted on the replay outcomes.
MIN_HISTORY = 12
MIN_CARDS = 2
PRIOR_SIZE = 10
MODEL_STRENGTH = 40
# These four original tapes predate stored start times. All started after
# noon UTC. Every other date requires a sourced start in the recording.
LEGACY_NOON_DATES = frozenset({"2026-06-20", "2026-07-11", "2026-07-18", "2026-07-25"})


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _phrase(value):
    # Preserve word order and every variant. 'Blood / Bloody' and
    # 'Blood / Bloody / Bloodied' are different contracts.
    if not isinstance(value, str):
        return ""
    words = [" ".join(part.split()).casefold() for part in value.split("/")]
    return " / ".join(words) if all(words) else ""


def _prob(value):
    return type(value) in (float, int) and 0 <= value <= 1


@dataclass(frozen=True)
class _Observation:
    day: date
    available: datetime
    phrase: str
    yes: int
    n: int


def _observations(history):
    observations = []
    seen = set()
    for row in history:
        day, available = _day(row.get("date")), _stamp(row.get("available_at"))
        phrase = _phrase(row.get("phrase"))
        n, yes = row.get("n"), row.get("yes")
        if (day and available and phrase and type(n) is int and type(yes) is int
                and n > 0 and 0 <= yes <= n and (day, phrase) not in seen):
            observations.append(_Observation(day, available, phrase, yes, n))
            seen.add((day, phrase))

    # Tapes lack settlement times and must never supply training outcomes.
    return observations


class _History:
    def __init__(self, observations: list[_Observation], day: date, as_of: datetime) -> None:
        self.groups = defaultdict(list)
        total, said = 0, 0
        for obs in observations:
            if obs.day < day and obs.available <= as_of:
                self.groups[obs.phrase].append(obs)
                total += obs.n
                said += obs.yes
        self.base = said / total if total else None

    def forecast(self, phrase: str, original: float | None, bid: float | None, ask: float | None) -> dict | None:
        group = self.groups.get(phrase, ())
        n, yes = sum(x.n for x in group), sum(x.yes for x in group)
        cards = len(group)
        if _prob(original):
            # Small-sample shrinkage toward the fight-specific prediction.
            weight = min(n / (n + MODEL_STRENGTH), 1 / 3)
            probability = original + weight * (yes / n - original) if n else original
            source = "blend" if n else "original"
        elif n >= MIN_HISTORY and cards >= MIN_CARDS:
            probability = (yes + PRIOR_SIZE * self.base) / (n + PRIOR_SIZE)
            source = "history"
        else:
            return None

        market_weight = consensus = None
        if _prob(bid) and _prob(ask) and bid <= ask:
            market_weight = 0.5 * (1 - (ask - bid)) ** 2
            consensus = probability + market_weight * ((ask + bid) / 2 - probability)
        return {
            "source": source, "probability": probability, "n": n, "yes": yes,
            "cards": cards, "consensus": consensus, "market_weight": market_weight,
        }


def _metrics(samples, names):
    # Each sample is (number of YES outcomes, number of trials, predictions).
    # The weighted form scores aggregate history without expanding every row.
    n = sum(count for _, count, _ in samples)
    metrics = {"n": n}
    for key in names:
        loss = brier = 0.0
        for yes, count, predictions in samples:
            p = predictions[key]
            q = min(max(p, 1e-4), 1 - 1e-4)
            loss -= yes * math.log(q) + (count - yes) * math.log1p(-q)
            brier += yes * (1 - p) ** 2 + (count - yes) * p ** 2
        metrics[key] = {"log_loss": loss / n if n else None, "brier": brier / n if n else None}
    return metrics


def _fallback_report(observations):
    # Score every resolved date at the start of its UTC day. No prices enter.
    by_day = defaultdict(list)
    for obs in observations:
        by_day[obs.day].append(obs)
    samples = []
    dates = 0
    for day in sorted(by_day):
        prior = _History(observations, day, datetime.combine(day, time(), timezone.utc))
        before = len(samples)
        for obs in by_day[day]:
            estimate = prior.forecast(obs.phrase, None, None, None)
            if estimate:
                samples.append((obs.yes, obs.n, {"history": estimate["probability"], "base": prior.base}))
        dates += len(samples) > before
    return {
        "eligible": sum(o.n for o in observations), "cards": dates,
        **_metrics(samples, ("base", "history")),
    }


def _frame(tape, day):
    cutoff = datetime.combine(day, time(12), timezone.utc)
    start = _stamp(tape.get("entry_deadline"))
    if day.isoformat() not in LEGACY_NOON_DATES:
        source = str(tape.get("entry_deadline_source") or "")
        if not start or not source.startswith(("https://www.ufc.com/", "https://ufc.com/")):
            return None, None
    choices = []
    for i, stamp in enumerate(tape.get("stamps") or []):
        at = _stamp(stamp)
        if at and at <= cutoff and (not start or at < start):
            choices.append((at, i))
    return max(choices, default=(None, None))


def _replay_report(observations, tapes, excluded):
    names = ("original", "market", "blend", "consensus")
    cards, total, predictions = [], [], {}
    for tape in tapes:
        day = _day(tape.get("event_date"))
        if not day:
            continue
        stamp, i = _frame(tape, day)
        prior = _History(observations, day, stamp) if stamp else None
        settled = [m for m in tape.get("markets") or [] if m.get("result") in ("yes", "no")]
        samples = []
        for row in settled:
            if prior is None:
                break
            if row.get("event_ticker") in excluded:
                continue
            sequences = [row.get(key) for key in ("model", "bid", "ask")]
            if any(not isinstance(seq, list) or i >= len(seq) or not _prob(seq[i]) for seq in sequences):
                continue
            original, bid, ask = (seq[i] for seq in sequences)
            if bid > ask:
                continue
            prediction = prior.forecast(_phrase(row.get("phrase")), original, bid, ask)
            if row.get("ticker"):
                predictions[row["ticker"]] = {
                    "probability": round(prediction["probability"], 6),
                    "consensus": round(prediction["consensus"], 6),
                    "n": prediction["n"], "yes": prediction["yes"], "cards": prediction["cards"],
                }
            samples.append((int(row["result"] == "yes"), 1, {
                "original": original, "market": (bid + ask) / 2,
                "blend": prediction["probability"], "consensus": prediction["consensus"],
            }))
        total.extend(samples)
        cards.append({"date": day.isoformat(), "eligible": len(settled),
                      "snapshot": stamp.isoformat() if stamp else None, **_metrics(samples, names)})
    return {
        "predictions": predictions,
        "cards": sorted(cards, key=lambda r: r["date"]),
        "overall": {"eligible": sum(c["eligible"] for c in cards), **_metrics(total, names)},
        "fallback": _fallback_report(observations),
    }


def enrich_forecasts(
    payload: dict, history: list[dict] | None = None, *, as_of: str | None = None,
) -> dict:
    """Annotate current market rows and measure replay quality without changing trade fields."""
    excluded = frozenset()
    if history is None:
        from .settlement_history import HISTORY, excluded_events, load_history

        # The UI also needs disqualified fight IDs on a fresh local build
        # or if the initial settlement API refresh was unavailable.
        if not (payload.get("settlement_history") or {}).get("cards"):
            payload["settlement_history"] = json.loads(HISTORY.read_text(encoding="utf-8"))
        history = load_history(payload)
        excluded = excluded_events(payload)
    tapes = payload.get("tapes") or []
    observations = _observations(history)
    now = _stamp(as_of or payload.get("generated_at"))
    if now:
        observations = [obs for obs in observations if obs.available <= now]
    payload["forecast_report"] = _replay_report(observations, tapes, excluded)

    deadlines = {c.get("event_date"): _stamp(c.get("entry_deadline"))
                 for c in payload.get("kalshi_cards") or []}
    priors = {}
    for row in payload.get("kalshi") or []:
        row.pop("research", None)
        day, phrase = _day(row.get("event_date")), _phrase(row.get("phrase"))
        if (not day or not phrase or not now or row.get("market_result")
                or row.get("event_ticker") in excluded
                or row.get("market_status") not in ("open", "active")):
            continue
        if row.get("rules_primary"):
            try:
                phrase_forms_from_rules({**row, "custom_strike": {"Word": row["phrase"]}})
            except RuleParseError:
                continue
        deadline = _stamp(row.get("entry_deadline")) or deadlines.get(row.get("event_date"))
        if (deadline and now >= deadline) or (not deadline and now.date() >= day):
            continue
        if day not in priors:
            priors[day] = _History(observations, day, now)
        # A stale price can never affect live consensus.
        stamp = _stamp(row.get("quote_timestamp") or row.get("snapshot_timestamp"))
        fresh = (not (payload.get("live_status") or {}).get("error") and stamp is not None
                 and 0 <= (now - stamp).total_seconds() <= 120)
        original = row.get("model_probability") if row.get("probability_source") == "fight_context_model" else None
        forecast = priors[day].forecast(
            phrase, original, row.get("yes_bid") if fresh else None, row.get("yes_ask") if fresh else None,
        )
        if forecast:
            row["research"] = forecast
    return payload
