#!/usr/bin/env python3
"""Publish the dashboard as a public static site on GitHub Pages.

The dashboard is plain HTML/JS/CSS fed by one data file. Validate the saved
payload and publish the page with every loader asset. The public page reads
the published snapshot when opened or reloaded; it cannot place trades.

The collector only pushes fresh, validated data. GitHub Actions stages
the interface from main. Both use normal fast-forward pushes.

Usage:
  python3 scripts/live/publish_site.py            # publish once
  python3 scripts/live/publish_site.py --if-due   # skip unless the throttle allows
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ufc_mentions.payload_validation import DATA_PREFIX, parse_payload

DASHBOARD = ROOT / "dashboard"
PUBLISH_MARKER = ROOT / "model_outputs" / ".site_publish_stamp"
PUBLISH_MIN_INTERVAL_SECONDS = 5 * 60
PUBLISH_LIVE_INTERVAL_SECONDS = 60
PUBLISH_IDLE_INTERVAL_SECONDS = 10 * 60
# Only deploy known public assets. Never glob scratch files from the Mac.
SITE_FILES = [
    "app.js", "styles.css", "base.css", "desk.css", "data.js",
    "src/motion.js", "src/charts.js", "src/select.js", "src/board.js", "src/timeline.js",
    "src/book.js", "src/model.js", "src/ledger.js", "src/pane.js", "src/palette.js", "src/live.js",
    "src/desk.js",
]
LOADER_LINE = "      const cacheBust = Date.now().toString();"


def publish_interval_seconds(today: str, live_event_dates: list[str]) -> int:
    """1-minute publishing while a listed card is on today's date; 10 minutes idle."""
    if today and any(date == today for date in live_event_dates):
        return PUBLISH_LIVE_INTERVAL_SECONDS
    return PUBLISH_IDLE_INTERVAL_SECONDS


def static_index(index_html: str, version: int | None = None) -> str:
    """Mark the published copy as a static site so the page behaves right.

    The stylesheet link gets a version query so browsers and the Pages CDN
    can never pair fresh markup with a stale cached stylesheet."""
    flag = "      window.STATIC_SITE = true;\n"
    if LOADER_LINE not in index_html:
        # A normal exception: SystemExit would slip past the caller's
        # `except Exception` and kill the always-on refresh thread.
        raise ValueError("dashboard/index.html changed shape; update publish_site.py")
    out = index_html.replace(LOADER_LINE, flag + LOADER_LINE, 1)
    stamp = int(time.time()) if version is None else version
    for name in SITE_FILES:
        if name.endswith(".css"):
            out = out.replace(f'href="{name}"', f'href="{name}?v={stamp}"')
    return out


def publish_due(now: float | None = None, interval_seconds: int | None = None) -> bool:
    now = time.time() if now is None else now
    interval = PUBLISH_MIN_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
    if not PUBLISH_MARKER.exists():
        return True
    return (now - PUBLISH_MARKER.stat().st_mtime) >= interval


def run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)


def public_snapshot(data: bytes) -> bytes:
    """Keep training paths (including local usernames) out of the public JSON."""
    payload = parse_payload(data.decode("utf-8"))
    changed = False
    for report in ("kalshi_audit_summary", "kalshi_context_backtest_summary"):
        metadata = payload.get(report) or {}
        for field in ("data_dir", "history", "rules_csv"):
            if field in metadata:
                del metadata[field]
                changed = True
    if not changed:
        return data
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return f"{DATA_PREFIX}{body};\n".encode()


def stage_site(site: Path, *, keep_data: bool = False) -> None:
    """Build from an explicit asset list. In CI use the existing Pages ledger."""
    site_data = site / "data.js"
    # Always stage into regular files, even in a separate checkout.
    for name in ("index.html", ".nojekyll", "src", *SITE_FILES):
        if (site / name).is_symlink():
            raise ValueError(f"unexpected symlink in Pages checkout: {name}")
    data = public_snapshot((site_data if keep_data else DASHBOARD / "data.js").read_bytes())
    version = hashlib.sha256()
    for name in SITE_FILES:
        if name == "data.js":
            continue
        (site / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DASHBOARD / name, site / name)
        if name.endswith(".css"):
            version.update((site / name).read_bytes())
    (site / "index.html").write_text(
        static_index((DASHBOARD / "index.html").read_text(encoding="utf-8"),
                     version=int(version.hexdigest()[:12], 16)),
        encoding="utf-8",
    )
    site_data.write_bytes(data)
    (site / ".nojekyll").write_text("", encoding="utf-8")


def stage_collector_data(site: Path, data: bytes) -> bool:
    """Only advance the feed. Reject stale local copies and preserve the UI."""
    target = site / "data.js"
    if target.is_symlink():
        raise ValueError("unexpected symlink in Pages checkout: data.js")
    current = parse_payload(target.read_text(encoding="utf-8"))
    candidate = parse_payload(data.decode("utf-8"))
    previous = datetime.fromisoformat(current["generated_at"])
    new = datetime.fromisoformat(candidate["generated_at"])
    if not previous.tzinfo or not new.tzinfo:
        raise ValueError("expected dated, timezone-aware snapshots")
    if new <= previous:
        return False
    for field in ("tapes", "trades", "tracking_positions"):
        if current.get(field) and not candidate.get(field):
            raise ValueError(f"refusing to publish a collector snapshot missing {field}")
    if current.get("settlement_history"):
        # Daily exchange history belongs to the cloud. Do not reset its cache
        # every time the local collector sends a new set of quotes.
        from ufc_mentions.forecast import enrich_forecasts
        candidate["settlement_history"] = current["settlement_history"]
        enrich_forecasts(candidate)
        body = json.dumps(candidate, sort_keys=True, separators=(",", ":"), allow_nan=False)
        data = f"{DATA_PREFIX}{body};\n".encode()
    target.write_bytes(public_snapshot(data))
    return True


def page_source_is_clean() -> bool:
    files = [f"dashboard/{name}" for name in ["index.html", *SITE_FILES] if name != "data.js"]
    result = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all", "--", *files],
        check=True, capture_output=True, text=True,
    )
    return not result.stdout.strip()


def publish(quiet: bool = False) -> str:
    if not page_source_is_clean():
        return "page changes are uncommitted; keeping the published site"
    data_file = DASHBOARD / "data.js"
    if not data_file.exists():
        return "no data.js yet; nothing to publish"
    remote = subprocess.run(
        ["git", "-C", str(ROOT), "remote", "get-url", "origin"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()

    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp)
        run(["git", "clone", "-q", "--depth=1", "--branch", "gh-pages",
             "--single-branch", "--", remote, "."], site)
        if not stage_collector_data(site, data_file.read_bytes()):
            return "published snapshot is newer or unchanged"
        run(["git", "config", "user.name", "agarakani"], site)
        run(["git", "config", "user.email", "236674347+agarakani@users.noreply.github.com"], site)
        run(["git", "add", "data.js"], site)
        run(["git", "commit", "-q", "-m", "Publish collector data"], site)
        # A racing cloud publish must win. The next poll will retry.
        run(["git", "push", "-q", "origin", "HEAD:gh-pages"], site)

    PUBLISH_MARKER.parent.mkdir(parents=True, exist_ok=True)
    PUBLISH_MARKER.touch()
    note = "published dashboard snapshot to gh-pages"
    if not quiet:
        print(note)
    return note


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--if-due", action="store_true",
                        help="respect the publish throttle instead of forcing")
    parser.add_argument("--stage-assets", type=Path, metavar="PAGES_CHECKOUT",
                        help="stage assets alongside the existing validated Pages snapshot")
    args = parser.parse_args()
    if args.stage_assets:
        stage_site(args.stage_assets, keep_data=True)
        return
    if args.if_due and not publish_due():
        print("published recently; skipping")
        return
    publish()


if __name__ == "__main__":
    main()
