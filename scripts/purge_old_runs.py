"""One-time cleanup of completed runs with old Git identities."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
from commit_email_guard import allowed

CUTOFF = "2026-12-22T00:00:00Z"


class CleanupError(Exception):
    pass


def request(method, suffix):
    url = "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/runs"
    req = Request(url + suffix, method=method, headers={
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
        "Accept": "application/vnd.github+json",
    })
    try:
        response = urlopen(req, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        quota = int(response.headers.get("x-ratelimit-remaining", "0"))
        data = json.load(response) if method == "GET" and response.status == 200 else None
        return response.status, quota, data


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(status, quota, expected):
    if quota < 200:
        raise CleanupError(f"status={status} 다음 시간에 다시 실행")
    if status not in expected:
        raise CleanupError(f"status={status}")


def read_runs(api):
    def period(lo, hi):
        def page(number):
            query = urlencode(dict(created=f"{stamp(lo)}..{stamp(hi)}", per_page=100, page=number))
            status, quota, data = api("GET", "?" + query)
            check(status, quota, (200,))
            return data

        first = page(1)
        count = first["total_count"]
        if count > 1000:
            if lo == hi:
                raise CleanupError("too many runs in one second")
            mid = (lo + hi) // 2
            rows = period(lo, mid) + period(mid + 1, hi)
        else:
            rows = list(first["workflow_runs"])
            for number in range(2, (count + 99) // 100 + 1):
                rows.extend(page(number)["workflow_runs"])
            if any(not stamp(lo) <= row["created_at"] <= stamp(hi) for row in rows):
                raise CleanupError("unexpected timestamp")
        if len(rows) != count or len({r["id"] for r in rows}) != count:
            raise CleanupError("incomplete listing")
        return rows

    return period(0, int(datetime.fromisoformat(CUTOFF.replace("Z", "+00:00")).timestamp()) - 1)


def targets(rows):
    selected = {}
    unknown = 0
    for row in rows:
        commit = row.get("head_commit") or {}
        emails = [(commit.get(role) or {}).get("email") for role in ("author", "committer")]
        if not all(emails):
            unknown += 1
        elif row["status"] == "completed" and not all(allowed(e.encode()) for e in emails):
            ident = row["id"]
            if type(ident) is not int or ident <= 0:
                raise CleanupError("invalid run id")
            selected[ident] = row
    return selected, unknown


def run(apply=False, api=request, sleep=time.sleep):
    deleted = gone = 0
    remaining = "unknown"
    try:
        rows = read_runs(api)
        pending, unknown = targets(rows)
        remaining = len(pending)
        dates = [r["created_at"] for r in pending.values()]
        print(f"PURGE runs={len(rows)} target={remaining} unknown={unknown} "
              f"oldest={min(dates, default='-')} newest={max(dates, default='-')}")
        files = Counter(os.path.basename(r["path"]) for r in pending.values())
        for name, count in sorted(files.items()):
            label = name if re.fullmatch(r"[\w.-]+\.ya?ml", name) else "other"
            print(f"PURGE workflow={label} target={count}")
        if not apply:
            return 0
        for index, ident in enumerate(pending):
            if index:
                sleep(1)
            status, quota, _ = api("DELETE", f"/{ident}")
            if status == 204:
                deleted += 1
            elif status == 404:
                gone += 1
            remaining = len(pending) - deleted - gone
            check(status, quota, (204, 404))
        remaining = "unknown"
        after, _ = targets(read_runs(api))
        remaining = len(after.keys() - pending.keys())
        return int(remaining != 0)
    except CleanupError as error:
        print(f"PURGE {error} remaining={remaining}")
        return 1
    except Exception:
        # Never echo API payloads or request details.
        print(f"PURGE request or data error remaining={remaining}")
        return 1
    finally:
        if apply:
            print(f"PURGE deleted={deleted} gone={gone} remaining={remaining}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    sys.exit(run(parser.parse_args().apply))
