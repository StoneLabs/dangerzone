"""End-to-end tests: the real CLI run against local bare remotes, dry-run
and push mode alike. Nothing here ever talks to GitHub."""

import subprocess

from conftest import (
    COLLEAGUE,
    FOREIGN,
    NEW,
    OLD,
    build_mixed,
    log_lines,
    refs,
    run_dz,
    run_git,
)


def test_dry_run_passes_checks_and_touches_nothing(factory, rundir, tmp_path,
                                                   signenv):
    remote = factory.make(build_mixed)
    before = refs(remote, signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv)

    assert r.returncode == 0, r.stdout + r.stderr
    assert "all checks passed" in r.stdout
    assert "OK (dry run, nothing pushed)" in r.stdout
    assert refs(remote, signenv) == before  # remote untouched
    # the untouched-idents table lists exactly the two foreign personas
    assert "2 untouched identities" in r.stdout
    assert f"{COLLEAGUE[0]} <{COLLEAGUE[1]}>" in r.stdout
    assert f"{FOREIGN[0]} <{FOREIGN[1]}>" in r.stdout


def test_push_rewrites_only_our_identity(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    before = log_lines(remote, signenv)
    root_sha = run_git(remote, "rev-list", "--max-parents=0", "main",
                       env=signenv).strip()

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "PUSHED ✓ (remote verified)" in r.stdout

    after = log_lines(remote, signenv)
    joined = "\n".join(after)
    # old identity gone, new one in its place
    assert OLD[1] not in joined
    assert f"{OLD[0]} <" not in joined
    assert f"{NEW[0]} <{NEW[1]}>" in joined
    # colleague (name contains the old name, foreign email) and foreign
    # idents survive verbatim
    assert f"{COLLEAGUE[0]} <{COLLEAGUE[1]}>" in joined
    assert f"{FOREIGN[0]} <{FOREIGN[1]}>" in joined
    # nothing but the idents changed: same subjects and author dates
    assert [l.split("|")[2:] for l in before] == \
           [l.split("|")[2:] for l in after]
    # the foreign root commit had no match and no moved parent: exact hash
    assert run_git(remote, "rev-list", "--max-parents=0", "main",
                   env=signenv).strip() == root_sha


def test_rewritten_commits_are_signed_and_verify(factory, rundir, tmp_path,
                                                 signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    shas = run_git(remote, "log", "--all", f"--author={NEW[1]}",
                   "--format=%H %G?", env=signenv).splitlines()
    assert len(shas) == 2  # c1 and c3
    assert all(line.endswith(" G") for line in shas), shas


def test_tag_surgery(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    # own annotated tag: re-signed as the new ident, date + message kept
    v1 = run_git(remote, "cat-file", "tag", "v1.0", env=signenv)
    assert f"tagger {NEW[0]} <{NEW[1]}>" in v1
    assert "release one" in v1
    assert "SSH SIGNATURE" in v1
    assert run_git(remote, "rev-parse", "v1.0^{commit}", env=signenv).strip() \
        == run_git(remote, "log", "--format=%H", "-1", "--grep",
                   "old ident work", "main", env=signenv).strip()

    # foreign annotated tag: retargeted (its target commit was re-hashed)
    # but the tagger ident stays foreign
    vbob = run_git(remote, "cat-file", "tag", "v-bob", env=signenv)
    assert f"tagger {FOREIGN[0]} <{FOREIGN[1]}>" in vbob
    assert run_git(remote, "rev-parse", "v-bob^{commit}", env=signenv).strip() \
        == run_git(remote, "log", "--format=%H", "-1", "--grep",
                   "colleague work", "main", env=signenv).strip()

    # lightweight tag: repointed at the rewritten commit
    assert run_git(remote, "rev-parse", "lw", env=signenv).strip() \
        == run_git(remote, "log", "--format=%H", "-1", "--grep",
                   "feature work", "--all", env=signenv).strip()


def test_email_match_is_case_insensitive(factory, rundir, tmp_path, signenv):
    def build(src, f):
        f.commit(src, (OLD[0], "JANE.old@Example.COM"), "shouty email")

    remote = factory.make(build)

    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    joined = "\n".join(log_lines(remote, signenv))
    assert "jane.old" not in joined.lower()
    assert f"{NEW[0]} <{NEW[1]}>" in joined


def test_similar_email_reported_but_not_rewritten(factory, rundir, tmp_path,
                                                  signenv):
    """jane.old+github@... folds to the same mailbox as jane.old@... but is
    not an exact match: without a TTY it must be reported, not purged."""
    def build(src, f):
        f.commit(src, (OLD[0], "jane.old+github@example.com"), "plus variant")

    remote = factory.make(build)
    before = refs(remote, signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "similar email(s) found but NOT purged" in r.stdout
    assert "jane.old+github@example.com" in r.stdout
    assert "SKIPPED (already clean)" in r.stdout
    assert refs(remote, signenv) == before


def test_mailbox_key_folding():
    from dangerzone.checks import _mailbox_key
    assert _mailbox_key("Jane.Old+tag@GoogleMail.com") == "janeold@gmail.com"
    assert _mailbox_key("j.a.n.e@corp.example") == "jane@corp.example"
    assert _mailbox_key("jane@corp.example") != _mailbox_key("jane@other.example")


def test_repo_without_our_identity_is_skipped(factory, rundir, tmp_path,
                                              signenv):
    def build(src, f):
        f.commit(src, FOREIGN, "bob only")
        # name contains the old name, but the email is not ours: no match
        f.commit(src, COLLEAGUE, "colleague only")

    remote = factory.make(build)
    before = refs(remote, signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKIPPED (already clean)" in r.stdout
    assert refs(remote, signenv) == before


def test_empty_repo_is_skipped(factory, rundir, tmp_path, signenv):
    remote = factory.make(lambda src, f: None)

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKIPPED (empty)" in r.stdout


def test_backup_is_pristine_and_restores_the_remote(factory, rundir,
                                                    tmp_path, signenv):
    remote = factory.make(build_mixed)
    before = refs(remote, signenv)

    run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    backup = rundir / "backups" / "acme" / remote.name
    assert backup.is_dir()
    # the backup predates the rewrite: old identity still present
    assert OLD[1] in "\n".join(log_lines(backup, signenv))
    assert refs(remote, signenv) != before  # push really happened

    # the documented restore path brings every ref back
    run_git(backup, "push", "--mirror", str(remote), env=signenv)
    assert refs(remote, signenv) == before


def test_no_backup_flag(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work", rundir, signenv,
           "--push", "--yes", "--no-backup")
    assert not (rundir / "backups").exists()


def test_dry_run_makes_no_backup(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work", rundir, signenv)
    assert not (rundir / "backups").exists()


def test_report_log_written(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work", rundir, signenv)

    report = (rundir / "report.log").read_text()
    assert "all checks passed" in report
    assert "OK (dry run, nothing pushed)" in report


def test_mirror_cleanup_and_keep_mirrors(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    work = tmp_path / "work"

    r = run_dz(remote, work, rundir, signenv)
    assert "local mirror deleted" in r.stdout
    assert not any(work.iterdir())

    r = run_dz(remote, work, rundir, signenv, "--keep-mirrors")
    assert (work / remote.name).is_dir()


def test_push_is_idempotent(factory, rundir, tmp_path, signenv):
    remote = factory.make(build_mixed)
    run_dz(remote, tmp_path / "work1", rundir, signenv, "--push", "--yes",
           "--no-backup")
    after_first = refs(remote, signenv)

    # a second run finds nothing left to rewrite and pushes nothing
    r = run_dz(remote, tmp_path / "work2", rundir, signenv, "--push", "--yes",
               "--no-backup")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SKIPPED (already clean)" in r.stdout
    assert refs(remote, signenv) == after_first


def test_declined_without_yes_needs_tty(factory, rundir, tmp_path, signenv):
    """--push without --yes and without a TTY must refuse to run at all."""
    remote = factory.make(build_mixed)
    before = refs(remote, signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push")

    assert r.returncode != 0
    assert refs(remote, signenv) == before
