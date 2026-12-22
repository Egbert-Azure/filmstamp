#!/usr/bin/env python3
# Refuses to publish private strings. The word list is personal and stays outside the repo:
# ~/.config/filmstamp/private-words.txt, one word or phrase per line, case ignored.
from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

ZERO = "0" * 40
NOREPLY = "@users.noreply.github.com"


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout


def words_file() -> Path:
    default = Path.home() / ".config" / "filmstamp" / "private-words.txt"
    return Path(os.environ.get("FILMSTAMP_PRIVATE_WORDS", default))


def load_words() -> list[str]:
    path = words_file()
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [w.strip().lower() for w in lines if w.strip() and not w.startswith("#")]


def texts(data: bytes) -> list[bytes]:
    """The bytes to search: the file, and for a zip also every entry in it."""
    if data[:4] != b"PK\x03\x04":
        return [data]
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return [data] + [zf.read(n) for n in zf.namelist()] + [n.encode() for n in zf.namelist()]


def found(data: bytes, words: list[str]) -> list[str]:
    lowered = data.decode("utf-8", errors="replace").lower()
    return [w for w in words if w in lowered]


def check_commits(commits: list[str], words: list[str]) -> list[str]:
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for commit in commits:
        short = commit[:7]
        meta = git("show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", commit)
        for w in found(meta, words):
            problems.append(f"{short}: commit message or author contains {w!r}")
        for email in git("show", "-s", "--format=%ae%n%ce", commit).decode().split():
            if not (email.endswith(NOREPLY) or email == "noreply@github.com"):  # the latter: edits on github.com
                problems.append(f"{short}: author email is not a GitHub noreply address")
        raw = git("diff-tree", "-r", "-z", "--root", "-m", "--no-commit-id", "--no-renames",
                  "--diff-filter=AM", commit).decode().split("\0")
        for info, name in zip(raw[::2], raw[1::2]):
            blob = info.split()[3]
            if (blob, name) in seen:
                continue
            seen.add((blob, name))
            for data in [name.encode(), *texts(git("cat-file", "blob", blob))]:
                for w in found(data, words):
                    problems.append(f"{short}: {name} contains {w!r}")
    return list(dict.fromkeys(problems))


def commits_to_push(stdin: str) -> list[str]:
    commits: list[str] = []
    for line in stdin.splitlines():
        _, local, _, remote = line.split()
        if local == ZERO:  # deleting a branch publishes nothing
            continue
        known = remote != ZERO and subprocess.run(
            ["git", "cat-file", "-e", remote], capture_output=True).returncode == 0
        spec = [f"{remote}..{local}"] if known else [local, "--not", "--remotes"]
        commits += git("rev-list", *spec).decode().split()
    return commits


def main(argv: list[str]) -> int:
    words = load_words()
    if not words:
        print(f"Private-word check: no word list at {words_file()}, so nothing may be pushed.", file=sys.stderr)
        return 1
    if "--all" in argv:
        commits = git("rev-list", "--all").decode().split()
    else:
        commits = commits_to_push(sys.stdin.read())
    problems = check_commits(commits, words)
    for p in problems:
        print(f"  {p}", file=sys.stderr)
    if problems:
        print(f"Private-word check failed: {len(problems)} problem(s). Nothing was pushed.", file=sys.stderr)
        return 1
    print(f"Private-word check passed ({len(commits)} commit(s)). Images and videos are not checked.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
