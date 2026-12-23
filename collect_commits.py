#!/usr/bin/env python3
"""Collect GitHub commits into a persistent, SHA-deduplicated archive."""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TOKEN = os.environ.get("GITHUB_TOKEN")
USERNAME = (os.environ.get("GITHUB_USERNAME") or "").strip()
ARCHIVE_PATH = Path("assets/commit_archive.json")
API = "https://api.github.com"
IST = ZoneInfo("Asia/Kolkata")
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
PAGE_SIZE = 100
MAX_SEARCH_PAGES = 10
OVERLAP_DAYS = 14


def headers():
    return {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def parse_commit(item):
    commit = item.get("commit") or {}
    committer = commit.get("committer") or {}
    timestamp = committer.get("date")
    sha = item.get("sha")
    if not sha or not timestamp:
        return None
    dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    local = dt.astimezone(IST)
    message = (commit.get("message") or "").splitlines()
    return {
        "sha": sha,
        "repository": (item.get("repository") or {}).get("full_name"),
        "timestamp_utc": dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "timestamp_ist": local.isoformat(),
        "date": local.date().isoformat(),
        "weekday": WEEKDAYS[local.weekday()],
        "hour": local.hour,
        "minute": local.minute,
        "message": message[0][:160] if message else "",
        "url": item.get("html_url"),
    }


def search_window(session, start, end):
    query = f"author:{USERNAME} committer-date:{start:%Y-%m-%d}..{end:%Y-%m-%d}"
    found = {}
    for page in range(1, MAX_SEARCH_PAGES + 1):
        response = session.get(
            f"{API}/search/commits",
            params={"q": query, "per_page": PAGE_SIZE, "page": page},
            timeout=45,
        )
        response.raise_for_status()
        payload = response.json()
        items = payload.get("items", [])
        for item in items:
            record = parse_commit(item)
            if record:
                found[record["sha"]] = record
        total = payload.get("total_count", 0)
        if page * PAGE_SIZE >= min(total, MAX_SEARCH_PAGES * PAGE_SIZE) or len(items) < PAGE_SIZE:
            break
        time.sleep(2.1)
    if payload.get("total_count", 0) > MAX_SEARCH_PAGES * PAGE_SIZE:
        print(
            f"WARNING: {start.date()}..{end.date()} exceeds the 1,000-result search cap.",
            file=sys.stderr,
        )
    return found


def main():
    if not TOKEN or not USERNAME:
        raise SystemExit("GITHUB_TOKEN and GITHUB_USERNAME are required")

    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if ARCHIVE_PATH.exists():
        archive = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
        archive_username = (archive.get("username") or "").strip()
        if archive_username.casefold() != USERNAME.casefold():
            raise RuntimeError(
                "Archive username mismatch; refusing to mix accounts. "
                f"Archive is for '{archive_username}', but GITHUB_USERNAME is '{USERNAME}'. "
                "Check the workflow environment variable before changing the archive."
            )
    else:
        archive = {
            "schema_version": 1,
            "username": USERNAME,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_updated": None,
            "last_successful_collection": None,
            "total_unique_commits": 0,
            "commits": {},
        }

    now = datetime.now(timezone.utc)
    previous = archive.get("last_successful_collection")
    if previous:
        watermark = datetime.fromisoformat(previous.replace("Z", "+00:00"))
        start = watermark - timedelta(days=OVERLAP_DAYS)
        mode = "incremental"
    else:
        start = now - timedelta(days=int(os.environ.get("COMMIT_BACKFILL_DAYS", "365")))
        mode = "initial backfill"

    existing = archive.setdefault("commits", {})
    added = 0
    session = requests.Session()
    session.headers.update(headers())

    print(f"Collecting {mode}: {start.date()} through {now.date()}")
    cursor = start
    while cursor < now:
        window_end = min(cursor + timedelta(days=7), now)
        batch = search_window(session, cursor, window_end)
        for sha, record in batch.items():
            if sha not in existing:
                existing[sha] = record
                added += 1
        cursor = window_end
        time.sleep(2.1)

    archive["last_updated"] = now.isoformat().replace("+00:00", "Z")
    archive["last_successful_collection"] = now.isoformat().replace("+00:00", "Z")
    archive["total_unique_commits"] = len(existing)
    archive["collection_mode"] = mode

    temp_path = ARCHIVE_PATH.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(archive, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(ARCHIVE_PATH)

    print(f"Archive: {ARCHIVE_PATH}")
    print(f"New unique commits: {added}")
    print(f"Total unique commits: {len(existing)}")


if __name__ == "__main__":
    main()
