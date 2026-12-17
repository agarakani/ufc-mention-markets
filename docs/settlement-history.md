# Where the phrase counts come from

The December 2026 snapshot in [settlement_history.json](../data/settlement_history.json) contains 1,250 phrase outcomes across 86 fights on 21 UFC card dates, January 24 through July 25, 2026. Of those contracts, 321 settled YES. These are resolved market labels. No additional price history or trade performance is inferred from them.

The importer reads the `KXFIGHTMENTION` series from Kalshi's public [events](https://api.elections.kalshi.com/trade-api/v2/events?series_ticker=KXFIGHTMENTION&limit=200), [markets](https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXFIGHTMENTION&limit=1000), and [historical markets](https://api.elections.kalshi.com/trade-api/v2/historical/markets?series_ticker=KXFIGHTMENTION&limit=1000) endpoints. It follows every cursor and deduplicates market tickers across endpoints.

## Inclusion rules

- Require a UFC settlement source URL in the event metadata. The same series includes boxing and other MMA promotions.
- Require finalized YES or NO outcomes and timezone-aware settlement timestamps for the fight. Exclude the whole fight if the event qualification contract settled YES. Older listings may have no qualification contract.
- Verify the exact contract wording against the primary rules. Count each phrase group once per eligible fight. A change in the recognized word forms creates a different group.
- Store only the card date, number of eligible fights, last settlement time and `[yes, total]` per phrase, plus the identifiers of disqualified events. The forecast uses counts only when their date precedes the target date and the latest included settlement was already available.

Kalshi settled the disqualification contracts for `KXFIGHTMENTION-26JUL18HOLSMI` and `KXFIGHTMENTION-26JUL25DULTUR` as YES. Their phrase markets settled NO by rule. The forecast evaluation excludes them because those results do not measure commentator speech. The original replay and paper records remain intact.

## Updating the data

The cloud job refreshes the published counts once a day after a successful check. Failed checks retain the previous counts and retry on the next run. A repeated cursor, conflicting settlement or loss of previously covered observations blocks the replacement. If Kalshi issues a correction that reduces coverage, review the underlying event before changing the baseline.

Run the following from the repository root to rebuild the checked-in snapshot from the public endpoints and verify the ingestion logic.

```sh
python -m ufc_mentions.settlement_history
python -m pytest -q tests/test_settlement_history.py tests/test_fight_series.py
```

The training inputs include different commentator eligibility rules across dates. Matching exact phrase wording reduces one source of inconsistency, but it does not eliminate changes to the broadcast rules or make contracts from the same fight independent.
