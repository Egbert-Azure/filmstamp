import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "check_private.py"
NOREPLY = "1+someone@users.noreply.github.com"


def _repo(tmp_path: Path, words: str = "secretname\n"):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "words.txt").write_text(words)

    def git(*args, email=NOREPLY):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t",
                   GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_EMAIL=email)
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env,
                       check=True, capture_output=True)

    def check():
        env = dict(os.environ, FILMSTAMP_PRIVATE_WORDS=str(tmp_path / "words.txt"))
        return subprocess.run([sys.executable, str(SCRIPT), "--all"], cwd=repo, env=env,
                              capture_output=True, text=True)

    git("init", "-q")
    return repo, git, check


def _commit(git, repo, name="a.txt", data=b"fine", message="m", **kw):
    (repo / name).write_bytes(data)
    git("add", name)
    git("commit", "-qm", message, **kw)


def test_clean_history_passes(tmp_path):
    repo, git, check = _repo(tmp_path)
    _commit(git, repo)
    assert check().returncode == 0


@pytest.mark.parametrize("kwargs", [
    {"data": b"Hello SecretName"}, {"name": "secretname.txt"}, {"message": "by secretname"},
    {"email": "me@example.com"},
])
def test_private_content_is_refused(tmp_path, kwargs):
    repo, git, check = _repo(tmp_path)
    _commit(git, repo, **kwargs)
    assert check().returncode == 1


def test_a_word_inside_a_zip_is_found_and_stays_found_after_removal(tmp_path):
    repo, git, check = _repo(tmp_path)
    with zipfile.ZipFile(tmp_path / "x.zip", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.json", '{"note": "secretname"}')
    _commit(git, repo, name="x.zip", data=(tmp_path / "x.zip").read_bytes())
    git("rm", "-q", "x.zip")
    git("commit", "-qm", "remove")
    assert "x.zip contains 'secretname'" in check().stderr


def test_no_word_list_refuses(tmp_path):
    repo, git, check = _repo(tmp_path, words="")
    _commit(git, repo)
    assert check().returncode == 1
