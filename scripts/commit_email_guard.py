"""Check raw Git identities without printing them."""
import argparse
import subprocess


def allowed(address):
    account, _, domain = address.lower().partition(b"@")
    return bool(account) and (
        domain == b"users.noreply.github.com"
        or (account, domain) in {(b"noreply", b"github.com"), (b"noreply", b"anthropic.com")}
    )


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("refs", nargs="+")
    refs = parser.parse_args().refs
    commits = problems = 0
    try:
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            print("COMMIT_EMAIL_GUARD shallow repository")
            return 1
        rows = git("log", "--format=%H%x00%ae%x00%ce", "--end-of-options", *refs, "--")
        for row in rows.splitlines():
            sha, author, committer = row.split(b"\0")
            commits += 1
            for role, address in (("author", author), ("committer", committer)):
                if not allowed(address):
                    problems += 1
                    print(f"COMMIT_EMAIL_GUARD not_allowed: {sha[:7].decode()} {role}")
    except (ValueError, subprocess.CalledProcessError):
        print("COMMIT_EMAIL_GUARD cannot read history")
        return 1
    print(f"COMMIT_EMAIL_GUARD commits={commits} problems={problems}")
    return int(problems != 0)


if __name__ == "__main__":
    raise SystemExit(main())
