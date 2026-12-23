#!/usr/bin/env python3
"""Collect commits from owned repositories into a persistent SHA-keyed archive."""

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
OVERLAP_DAYS = 14


def headers():
    return {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def request_json(session, url, params=None):
    response = session.get(url, params=params, timeout=45)
    if response.status_code == 403:
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")
        if remaining == "0" and reset:
            reset_at = datetime.fromtimestamp(int(reset), timezone.utc).isoformat()
            raise RuntimeError(
                f"GitHub core API rate limit exhausted; resets at {reset_at}. "
                "The archive was not marked complete. Re-run the workflow after reset."
            )
        raise RuntimeError(
            "GitHub returned 403. Check token access to the repositories and API rate limits. "
            f"Response: {response.text[:500]}"
        )
    if response.status_code == 401:
        raise RuntimeError("GitHub returned 401 Unauthorized. Check the STATS_TOKEN secret.")
    response.raise_for_status()
    return response.json()


def parse_commit(item, repo_full_name):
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
        "repository": repo_full_name,
        "timestamp_utc": dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "timestamp_ist": local.isoformat(),
        "date": local.date().isoformat(),
        "weekday": WEEKDAYS[local.weekday()],
        "hour": local.hour,
        "minute": local.minute,
        "message": message[0][:160] if message else "",
        "url": item.get("html_url"),
    }


def list_owned_repositories(session):
    repos = []
    page = 1
    while True:
        batch = request_json(
            session,
            f"{API}/user/repos",
            params={
                "visibility": "all",
                "affiliation": "owner",
                "per_page": PAGE_SIZE,
                "page": page,
                "sort": "pushed",
                "direction": "desc",
            },
        )
        if not batch:
            break
        repos.extend(
            repo for repo in batch
            if not repo.get("fork") and not repo.get("archived")
        )
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return repos


def collect_repository_commits(session, repo, start, end, existing):
    full_name = repo["full_name"]
    added = 0
    page = 1
    while True:
        batch = request_json(
            session,
            f"{API}/repos/{full_name}/commits",
            params={
                "author": USERNAME,
                "since": start.isoformat().replace("+00:00", "Z"),
                "until": end.isoformat().replace("+00:00", "Z"),
                "per_page": PAGE_SIZE,
                "page": page,
            },
        )
        if not batch:
            break
        for item in batch:
            record = parse_commit(item, full_name)
            if record and record["sha"] not in existing:
                existing[record["sha"]] = record
                added += 1
        if len(batch) < PAGE_SIZE:
            break
        page += 1
        time.sleep(0.15)
    return added


def main():
    if not TOKEN or not USERNAME:
        raise SystemExit("GITHUB_TOKEN and GITHUB_USERNAME are required")

    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if ARCHIVE_PATH.exists():
        archive = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
        archive_username = (archive.get("username") or "").strip()
        if archive_username.casefold() != USERNAME.casefold():
            raise RuntimeError(
                f"Archive is for '{archive_username}', but GITHUB_USERNAME is '{USERNAME}'."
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
        backfill_days = int(os.environ.get("COMMIT_BACKFILL_DAYS", "3650"))
        start = now - timedelta(days=backfill_days)
        mode = "initial backfill"

    existing = archive.setdefault("commits", {})
    session = requests.Session()
    session.headers.update(headers())

    print(f"Collecting {mode}: {start.date()} through {now.date()}")
    repos = list_owned_repositories(session)
    print(f"Found {len(repos)} owned, non-fork, non-archived repositories.")

    total_added = 0
    for index, repo in enumerate(repos, start=1):
        print(f"[{index}/{len(repos)}] Collecting {repo['full_name']}...")
        added = collect_repository_commits(session, repo, start, now, existing)
        total_added += added
        print(f"  Added {added} new commits; archive now has {len(existing)} unique SHAs.")
        time.sleep(0.2)

    archive["last_updated"] = now.isoformat().replace("+00:00", "Z")
    archive["last_successful_collection"] = now.isoformat().replace("+00:00", "Z")
    archive["total_unique_commits"] = len(existing)
    archive["collection_mode"] = mode
    archive["collection_scope"] = "owned, non-fork, non-archived repositories"
    archive["repositories_scanned"] = len(repos)

    temp_path = ARCHIVE_PATH.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(archive, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(ARCHIVE_PATH)

    print(f"Archive: {ARCHIVE_PATH}")
    print(f"New unique commits this run: {total_added}")
    print(f"Total unique commits: {len(existing)}")


if __name__ == "__main__":
    main()
