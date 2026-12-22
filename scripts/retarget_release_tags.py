"""Match lightweight tags to rewritten history. Default to a read-only plan."""
import argparse
from collections import defaultdict
import hashlib
import json
import os
import re
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def report(line):
    token = os.getenv("GITHUB_TOKEN")
    if token:
        line = line.replace(token, "***")
    line = re.sub(r"\S*@\S*", "[redacted]", line).replace("\n", " ").replace("\r", " ")
    print(line)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as summary:
            print(line, file=summary)


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def fingerprint(sha):
    headers, message = git("cat-file", "commit", sha).split(b"\n\n", 1)
    fields = {}
    for line in headers.splitlines():
        key, _, value = line.partition(b" ")
        if key in (b"author", b"committer"):
            name, identity = value.rsplit(b" <", 1)
            fields[key] = (name, identity.rsplit(b"> ", 1)[1])
        elif key == b"tree":
            fields[key] = value
    return fields[b"tree"], fields[b"author"], fields[b"committer"], message


def plan():
    history = set(git("rev-list", "HEAD").decode().splitlines())
    index = defaultdict(list)
    for sha in history:
        index[fingerprint(sha)].append(sha)

    moves = {}
    details = []
    annotated = already = unmatched = 0
    fmt = "%(objecttype) %(objectname) %(refname:strip=2)"
    tags = git("for-each-ref", "--sort=refname", "--format=" + fmt, "refs/tags/")
    for row in tags.splitlines():
        kind, old, tag = row.decode(errors="replace").split(" ", 2)
        if kind == "tag":
            annotated += 1
            continue
        valid = re.fullmatch(r"[A-Za-z0-9._-]+", tag)
        if valid and old in history:
            already += 1
            continue
        candidates = index[fingerprint(old)] if kind == "commit" else []
        if valid and len(candidates) == 1:
            moves[tag] = candidates[0]
            details.append(f"{tag} {old[:7]} -> {moves[tag][:7]}")
        else:
            unmatched += 1
            details.append(f"{tag} {old[:7]} unmatched({len(candidates)})")

    data = "".join(f"{tag} {sha}\n" for tag, sha in sorted(moves.items()))
    report(f"RETARGET move={len(moves)} already={already} annotated={annotated} unmatched={unmatched}")
    report("RETARGET plan_sha256=" + hashlib.sha256(data.encode()).hexdigest())
    for line in details:
        report(line)
    return moves, unmatched


class ApiError(Exception):
    pass


def api(tag, sha=None):
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    endpoint = "refs" if sha else "ref"
    request = Request(
        f"https://api.github.com/repos/{repo}/git/{endpoint}/tags/{tag}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="PATCH" if sha else "GET",
        data=json.dumps({"sha": sha, "force": True}).encode() if sha else None,
    )
    try:
        with urlopen(request, timeout=20) as response:
            if not sha:
                return json.load(response)["object"]["sha"]
    except HTTPError as exc:
        if not sha and exc.code == 404:
            return None
        try:
            message = json.load(exc)["message"]
        except (ValueError, KeyError, TypeError, OSError):
            message = exc.reason
        raise ApiError(f"HTTP {exc.code} {message}") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise ApiError("request failed") from None


def apply(moves, request, sleep):
    applied = mismatch = 0
    gone = set()
    for i, (tag, sha) in enumerate(moves.items()):
        if i:
            sleep(1)
        try:
            request(tag, sha)
            applied += 1
        except ApiError as error:
            try:
                if request(tag) is None:
                    gone.add(tag)
                    continue
            except ApiError as read_error:
                report(f"{tag} {read_error}")
            report(f"{tag} {error}")
            break
    else:
        for tag, sha in moves.items():
            try:
                current = request(tag)
            except ApiError as error:
                report(f"{tag} {error}")
                mismatch += 1
                continue
            if current is None:
                gone.add(tag)
            elif current != sha:
                report(f"{tag} mismatch")
                mismatch += 1

    remaining = max(0, len(moves) - applied - len(gone))
    report(f"RETARGET applied={applied} gone={len(gone)} remaining={remaining} mismatch_after={mismatch}")
    return int(bool(remaining or mismatch))


def main(argv=None, request=api, sleep=time.sleep):
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            report("RETARGET shallow repository")
            return 1
        moves, unmatched = plan()
    except (subprocess.CalledProcessError, KeyError, IndexError, ValueError):
        report("RETARGET cannot read history")
        return 1
    if unmatched or not args.apply:
        return int(bool(unmatched))
    return apply(moves, request, sleep)


if __name__ == "__main__":
    raise SystemExit(main())
