"""Shared fixtures for the end-to-end tests.

Every test drives the real CLI (a subprocess, no TTY) against local bare
"remotes" via --url-template, so the full pipeline INCLUDING force-pushes is
exercised without ever talking to GitHub. Signing runs against a throwaway
passphrase-less SSH key in an isolated global git config, never against the
developer's real keys or agent.

Identities are generic test personas:
  OLD        the identity being purged
  NEW        its replacement
  COLLEAGUE  someone else whose name CONTAINS the old name (must survive)
  FOREIGN    an unrelated contributor (must stay byte-identical)
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

OLD = ("Jane Legacy", "jane.old@example.com")
NEW = ("Jane Doe", "jane.new@example.com")
COLLEAGUE = ("Jane Legacyson", "colleague@example.com")
FOREIGN = ("Bob Builder", "bob@example.com")

BASE_ARGS = [
    "--old-email", OLD[1], "--new-email", NEW[1],
    "--old-name", OLD[0], "--new-name", NEW[0],
]


def run_git(cwd, *args, env=None, data=None):
    r = subprocess.run(["git", *args], cwd=cwd, env=env, input=data,
                       capture_output=True, text=True)
    assert r.returncode == 0, f"git {' '.join(args)} failed:\n{r.stderr}"
    return r.stdout


@pytest.fixture(scope="session")
def signenv(tmp_path_factory):
    """Environment for every git/CLI call in the tests: an isolated global
    git config with a fresh SSH signing key and an allowed_signers entry for
    the NEW email, so rewritten commits sign AND verify (%G? = G)."""
    d = tmp_path_factory.mktemp("signing")
    key = d / "signing_key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-q",
         "-f", str(key), "-C", "dz-test"],
        check=True,
    )
    pub = " ".join((d / "signing_key.pub").read_text().split()[:2])
    allowed = d / "allowed_signers"
    allowed.write_text(f"{NEW[1]} {pub}\n")
    (d / "gitconfig").write_text(
        f"[user]\n\tsigningkey = {key}\n"
        "[gpg]\n\tformat = ssh\n"
        f'[gpg "ssh"]\n\tallowedSignersFile = {allowed}\n'
        "[init]\n\tdefaultBranch = main\n"
    )
    return dict(
        os.environ,
        GIT_CONFIG_GLOBAL=str(d / "gitconfig"),
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )


class RepoFactory:
    """Builds working repos with scripted identities and mirrors them into
    bare repos that play the role of the GitHub remote."""

    def __init__(self, root, env):
        self.root, self.env, self.n = root, env, 0

    def ident_env(self, ident, date):
        name, email = ident
        return dict(
            self.env,
            GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
            GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email,
            GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date,
        )

    def commit(self, src, ident, msg, date="2020-01-01T12:00:00+09:00",
               fname="f.txt", sign=False):
        return self.commit_split(src, ident, ident, msg, date=date,
                                 fname=fname, sign=sign)

    def commit_split(self, src, author, committer, msg,
                     date="2020-01-01T12:00:00+09:00", fname="f.txt",
                     sign=False):
        """A commit whose author and committer differ (rebases, patches
        applied by someone else)."""
        name, email = author
        env = dict(
            self.ident_env(committer, date),
            GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
        )
        with (src / fname).open("a") as f:
            f.write(msg.splitlines()[0] + "\n")
        run_git(src, "add", "-A", env=self.env)
        run_git(src, "commit", "-q", *(["-S"] if sign else []), "-m", msg,
                env=env)
        return run_git(src, "rev-parse", "HEAD", env=self.env).strip()

    def make(self, build):
        """Run `build(src, factory)` in a fresh repo, then mirror it into a
        bare remote. Returns the remote path."""
        self.n += 1
        src = self.root / f"src{self.n}"
        src.mkdir()
        run_git(src, "init", "-q", ".", env=self.env)
        build(src, self)
        remote = self.root / f"remote{self.n}.git"
        run_git(self.root, "clone", "-q", "--mirror", str(src), str(remote),
                env=self.env)
        return remote


@pytest.fixture
def factory(tmp_path, signenv):
    return RepoFactory(tmp_path, signenv)


@pytest.fixture
def rundir(tmp_path):
    """cwd for the CLI: report.log and backups/ land here."""
    d = tmp_path / "rundir"
    d.mkdir()
    return d


def run_dz_repos(repo_names, remotes_dir, workdir, rundir, env, *extra):
    """Invoke the real CLI non-interactively for several repos at once."""
    r = subprocess.run(
        [sys.executable, "-m", "dangerzone.cli", *BASE_ARGS,
         "--repos", *repo_names,
         "--url-template", f"{remotes_dir}/{{name}}.git",
         "--work-dir", str(workdir), *extra],
        cwd=rundir, env=env, capture_output=True, text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "Traceback" not in r.stderr, r.stderr
    return r


def run_dz(remote, workdir, rundir, env, *extra):
    """Invoke the real CLI non-interactively against a local bare remote."""
    repo = f"acme/{remote.name.removesuffix('.git')}"
    return run_dz_repos([repo], remote.parent, workdir, rundir, env, *extra)


# --- snapshot helpers -------------------------------------------------------


def refs(remote, env):
    out = run_git(remote, "for-each-ref",
                  "--format=%(refname) %(objectname)", env=env)
    return dict(line.split() for line in out.splitlines())


def log_lines(remote, env):
    """One line per commit across all refs:
    'author <ae>|committer <ce>|iso author date|subject'."""
    out = run_git(remote, "log", "--all",
                  "--format=%an <%ae>|%cn <%ce>|%ad|%s",
                  "--date=iso-strict", env=env)
    return sorted(out.splitlines())


def topology(remote, env):
    """The commit graph keyed by (unique) subject: {subject: [parent
    subjects in order]}. Hashes change across a rewrite, subjects and the
    graph shape must not."""
    out = run_git(remote, "log", "--all", "--format=%H|%P|%s", env=env)
    subj, parents = {}, {}
    for line in out.splitlines():
        h, p, s = line.split("|", 2)
        subj[h], parents[h] = s, p.split()
    return {subj[h]: [subj[p] for p in ps] for h, ps in parents.items()}


def sha_by_subject(remote, subject, env):
    out = run_git(remote, "log", "--all", "--format=%H", "-1",
                  "--fixed-strings", "--grep", subject, env=env)
    assert out.strip(), f"no commit with subject {subject!r}"
    return out.strip()


def build_mixed(src, f):
    """The standard fixture history:

      c0 root by FOREIGN            (no match, no moved parent: keeps hash)
      c1 by OLD, tag v1.0 by OLD    (rewritten; own tag re-signed)
      c2 by COLLEAGUE, tag v-bob by FOREIGN
                                    (name contains old name but foreign email:
                                     ident kept; foreign tag retargeted)
      c3 by OLD on branch 'feature', lightweight tag 'lw'
      merge of 'feature' by FOREIGN (re-hashed descendant only)
    """
    f.commit(src, FOREIGN, "root by bob", date="2019-06-01T09:00:00+09:00")
    c1 = f.commit(src, OLD, "old ident work", date="2020-01-01T12:00:00+09:00")
    run_git(src, "tag", "-a", "-m", "release one", "v1.0", c1,
            env=f.ident_env(OLD, "2020-01-02T12:00:00+09:00"))
    c2 = f.commit(src, COLLEAGUE, "colleague work",
                  date="2020-02-01T12:00:00+09:00")
    run_git(src, "tag", "-a", "-m", "bobs tag", "v-bob", c2,
            env=f.ident_env(FOREIGN, "2020-02-02T12:00:00+09:00"))
    run_git(src, "checkout", "-q", "-b", "feature", c1, env=f.env)
    c3 = f.commit(src, OLD, "feature work", date="2020-03-01T12:00:00+09:00",
                  fname="g.txt")
    run_git(src, "tag", "lw", c3, env=f.env)
    run_git(src, "checkout", "-q", "main", env=f.env)
    run_git(src, "merge", "-q", "--no-ff", "-m", "merge feature", "feature",
            env=f.ident_env(FOREIGN, "2020-04-01T12:00:00+09:00"))
