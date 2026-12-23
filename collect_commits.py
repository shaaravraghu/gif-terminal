#!/usr/bin/env python3
"""Collect commits from owned repositories into a persistent SHA-keyed archive.

The archive is checkpointed after each repository. The collection watermark
is advanced only after the entire repository scan finishes successfully.
"""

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

    if response.status_code == 401:
        raise RuntimeError(
            "GitHub returned 401 Unauthorized. Check the STATS_TOKEN secret."
        )

    if response.status_code == 403:
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")
        if remaining == "0" and reset:
            reset_at = datetime.fromtimestamp(
                int(reset), timezone.utc
            ).isoformat()
            raise RuntimeError(
                f"GitHub core API rate limit exhausted; resets at {reset_at}. "
                "The archive has been checkpointed and the collection watermark "
                "has not advanced. Re-run after the reset."
            )
        raise RuntimeError(
            "GitHub returned 403. Check token access and secondary rate limits. "
            f"Response: {response.text[:500]}"
        )

    response.raise_for_status()
    return response.json()


def save_archive(archive):
    """Atomically checkpoint the archive so an interrupted run loses no progress."""
    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    archive["total_unique_commits"] = len(archive.get("commits", {}))
    archive["last_updated"] = (
        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )

    temp_path = ARCHIVE_PATH.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(archive, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(ARCHIVE_PATH)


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
        "timestamp_utc": (
            dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        ),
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
    """Return (new_commit_count, empty_repository).

    GitHub returns HTTP 409 with 'Git Repository is empty.' for repositories
    that have no commits. Treat that as a repository-level skip, not a fatal
    collection failure.
    """
    full_name = repo["full_name"]
    added = 0
    page = 1

    while True:
        response = session.get(
            f"{API}/repos/{full_name}/commits",
            params={
                "author": USERNAME,
                "since": start.isoformat().replace("+00:00", "Z"),
                "until": end.isoformat().replace("+00:00", "Z"),
                "per_page": PAGE_SIZE,
                "page": page,
            },
            timeout=45,
        )

        if response.status_code == 409:
            try:
                message = response.json().get("message", "Repository conflict")
            except ValueError:
                message = response.text[:250]
            print(
                f"  SKIP: {full_name} returned HTTP 409 ({message}). "
                "It may be an empty repository.",
                flush=True,
            )
            return added, True

        if response.status_code == 401:
            raise RuntimeError(
                "GitHub returned 401 Unauthorized while reading "
                f"{full_name}. Check STATS_TOKEN."
            )

        if response.status_code == 403:
            remaining = response.headers.get("X-RateLimit-Remaining")
            reset = response.headers.get("X-RateLimit-Reset")
            if remaining == "0" and reset:
                reset_at = datetime.fromtimestamp(
                    int(reset), timezone.utc
                ).isoformat()
                raise RuntimeError(
                    f"GitHub core API rate limit exhausted while reading "
                    f"{full_name}; resets at {reset_at}. Progress is checkpointed."
                )
            raise RuntimeError(
                f"GitHub returned 403 for {full_name}: {response.text[:400]}"
            )

        response.raise_for_status()
        batch = response.json()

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

    return added, False


def main():
    if not TOKEN or not USERNAME:
        raise SystemExit("GITHUB_TOKEN and GITHUB_USERNAME are required")

    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)

    if ARCHIVE_PATH.exists():
        archive = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
        archive_username = (archive.get("username") or "").strip()

        if archive_username.casefold() != USERNAME.casefold():
            raise RuntimeError(
                f"Archive is for '{archive_username}', but "
                f"GITHUB_USERNAME is '{USERNAME}'."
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

    existing = archive.setdefault("commits", {})
    if not isinstance(existing, dict):
        raise RuntimeError("Archive 'commits' must be a SHA-keyed JSON object.")

    now = datetime.now(timezone.utc)
    previous = archive.get("last_successful_collection")

    if previous:
        watermark = datetime.fromisoformat(previous.replace("Z", "+00:00"))
        start = watermark - timedelta(days=OVERLAP_DAYS)
        mode = "incremental"
    else:
        backfill_days = int(
            os.environ.get("COMMIT_BACKFILL_DAYS", "3650")
        )
        start = now - timedelta(days=backfill_days)
        mode = "initial backfill"

    session = requests.Session()
    session.headers.update(headers())

    print(
        f"Collecting {mode}: {start.date()} through {now.date()}",
        flush=True,
    )

    repos = list_owned_repositories(session)
    print(
        f"Found {len(repos)} owned, non-fork, non-archived repositories.",
        flush=True,
    )

    archive["collection_in_progress"] = True
    archive["collection_started_at"] = (
        now.isoformat().replace("+00:00", "Z")
    )
    archive["collection_mode"] = mode
    archive["collection_scope"] = (
        "owned, non-fork, non-archived repositories"
    )
    archive["repositories_total"] = len(repos)
    archive["repositories_checkpointed"] = 0
    archive.setdefault("skipped_empty_repositories", [])
    save_archive(archive)

    total_added = 0
    skipped_empty = set(archive.get("skipped_empty_repositories", []))

    for index, repo in enumerate(repos, start=1):
        full_name = repo["full_name"]
        print(
            f"[{index}/{len(repos)}] Collecting {full_name}...",
            flush=True,
        )

        added, was_empty = collect_repository_commits(
            session, repo, start, now, existing
        )
        total_added += added

        if was_empty:
            skipped_empty.add(full_name)

        archive["skipped_empty_repositories"] = sorted(skipped_empty)
        archive["repositories_checkpointed"] = index
        save_archive(archive)

        print(
            f"  Added {added} new commits; archive now has "
            f"{len(existing)} unique SHAs. Checkpoint saved.",
            flush=True,
        )
        time.sleep(0.2)

    # Only advance the watermark after every listed repository was processed.
    archive["last_successful_collection"] = (
        now.isoformat().replace("+00:00", "Z")
    )
    archive["collection_in_progress"] = False
    archive["repositories_scanned"] = len(repos)
    archive["repositories_checkpointed"] = len(repos)
    archive["total_unique_commits"] = len(existing)
    save_archive(archive)

    print(f"Archive: {ARCHIVE_PATH}", flush=True)
    print(f"New unique commits this run: {total_added}", flush=True)
    print(f"Total unique commits: {len(existing)}", flush=True)
    print(
        f"Empty repositories skipped: {len(skipped_empty)}",
        flush=True,
    )


if __name__ == "__main__":
    main()
