# How the research forecasts work

The original fight model predicts whether an announcer will use a phrase in
one fight. The research layer adds recent broadcast evidence, then optionally
compares it with an order book. It never changes the original prediction,
paper-entry rules or recorded trades.

## Three probabilities

- **Independent blend.** Start with the saved fight probability. For the exact
  phrase and its accepted variants, find the fraction of earlier qualified
  markets that settled YES. Assign that rate a weight of
  `min(n / (n + 40), 1/3)`, where `n` is the number of earlier settlements.
  The fight prediction gets the remaining weight. With no prior observations
  the original prediction stands. No prices enter this calculation.
- **Consensus.** Move the independent estimate toward the YES bid-ask
  midpoint. The midpoint gets weight `0.5 × (1 − spread)²`, where spread is
  the ask minus bid on a 0 to 1 scale. Wide spreads get less weight. Live
  calculations require a two-sided, uncrossed quote no older than two minutes
  at refresh time. A price-informed forecast is unsuitable as independent
  evidence that the market is mispriced.
- **History only.** Without a fight model, require at least 12 earlier
  settlements across two or more dates for the exact phrase. Smooth the
  estimate with ten observations at the overall earlier YES rate, giving
  `(phrase YES count + 10 × overall rate) / (n + 10)`. This estimates how
  often the phrase resolves YES across fights. It cannot distinguish the two
  fighters. No estimate is available for an unsupported phrase.

The weights are fixed heuristics. Earlier outcomes qualify only when their
card date precedes the target date and the recorded settlement time is at or
before the forecast. The phrase must preserve every word form in order, so
"Blood / Bloody" differs from "Blood / Bloody / Bloodied". A conflicting rule
description blocks the live research forecast. Markets must still be open,
before the verified start or, when the start is unknown, before the UTC event
date. All research forecasts are display only.

## Paired replay

For each card, use the final sampled frame at or before noon UTC on fight day
and before the earliest verified start. New tapes without a sourced start
are skipped. Score only resolved
contracts with an original model estimate, a valid bid and ask, and a qualifying
fight. Every column uses those same contracts. The four archived cards used
here started after noon UTC. The tape contains rounded, downsampled quotes
with missing values carried forward. Execution at a recorded price is never
guaranteed. The original calibration report used the fuller local price log, a
single-quote fallback and different eligibility rules.

The initial replay has 338 of 378 contracts. Fourteen lacked the necessary
pre-cutoff observations. Twenty-six were on fights whose "Event does not
qualify" contracts resolved YES. Lower log loss and Brier scores are better.

| Card date | Contracts | Original log loss | Blend | Consensus | Market |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-06-20 | 78 | 0.4369 | 0.4336 | 0.4296 | 0.4377 |
| 2026-07-11 | 117 | 0.4515 | 0.4548 | 0.4658 | 0.4875 |
| 2026-07-18 | 78 | 0.6351 | 0.6112 | 0.5972 | 0.5931 |
| 2026-07-25 | 65 | 0.5533 | 0.5314 | 0.5314 | 0.5019 |
| **All** | **338** | **0.5100** | **0.5007** | **0.5004** | **0.5031** |
| **All, Brier score** | **338** | **0.1726** | **0.1691** | **0.1686** | **0.1681** |

Log loss penalizes confident misses more heavily. Brier score is average
squared probability error. The independent blend improved on the original
on three of four nights by log loss. The market had the best overall Brier
score. Contracts within one broadcast share commentators, fighters and
context. Four nights offer little evidence about new cards and cannot
establish a trading advantage. The research comparison is retrospective.
Only future cards can test the design prospectively.

## History-only coverage

For a wider comparison, predict each phrase at midnight UTC at the beginning
of its event date using earlier available settlements. Score the fallback
against the overall earlier YES rate on exactly the same contracts. The
initial history contains 1,250 settlements on 21 dates. The minimum sample
rule covers 900 contracts on 16 dates. History-only log loss was 0.5018
versus 0.5621 for the earlier base rate, and Brier score was 0.1672 versus
0.1872. This comparison includes different markets from the paired replay.

## Reproduce the scores

With a published snapshot saved as `dashboard/data.js`, run from the
repository root.

```bash
python - <<'PY'
from pathlib import Path
from pprint import pprint
from ufc_mentions.forecast import enrich_forecasts
from ufc_mentions.payload_validation import load_payload
report = enrich_forecasts(load_payload(Path("dashboard/data.js")))["forecast_report"]
for key in ("cards", "overall", "fallback"):
    pprint(report[key])
PY
```

The report updates as the settlement archive or replay tapes change. Each
replay forecast is keyed by ticker under `forecast_report.predictions`.
The per-card `snapshot` field identifies the time at which it was evaluated.
