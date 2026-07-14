"""Elaborate end-to-end scenarios: tricky topologies, split idents, unusual
messages and refs, failure paths, multi-repo runs. Like test_e2e.py, every
test drives the real CLI against local bare remotes — nothing touches
GitHub."""

from conftest import (
    COLLEAGUE,
    FOREIGN,
    NEW,
    OLD,
    log_lines,
    refs,
    run_dz,
    run_dz_repos,
    run_git,
    sha_by_subject,
    topology,
)


def test_octopus_merge_topology_preserved(factory, rundir, tmp_path, signenv):
    """A 4-parent octopus merge on top of a rewritten base: the graph shape
    and parent ORDER must survive the rewrite exactly."""
    def build(src, f):
        f.commit(src, OLD, "base")
        for i, ident in ((1, FOREIGN), (2, COLLEAGUE), (3, OLD)):
            run_git(src, "checkout", "-q", "-b", f"b{i}", "main", env=f.env)
            f.commit(src, ident, f"b{i} work", fname=f"b{i}.txt")
        run_git(src, "checkout", "-q", "main", env=f.env)
        f.commit(src, FOREIGN, "main work", fname="m.txt")
        run_git(src, "merge", "-q", "-m", "octopus merge", "b1", "b2", "b3",
                env=f.ident_env(FOREIGN, "2022-01-01T12:00:00+09:00"))

    remote = factory.make(build)
    shape = topology(remote, signenv)
    assert len(shape["octopus merge"]) == 4  # sanity: it really is an octopus

    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "all checks passed" in r.stdout
    assert topology(remote, signenv) == shape


def test_author_committer_split_idents(factory, rundir, tmp_path, signenv):
    """Only the half of the ident that is ours may change: author OLD with a
    foreign committer, and the reverse."""
    def build(src, f):
        f.commit_split(src, OLD, FOREIGN, "authored by us")
        f.commit_split(src, FOREIGN, OLD, "committed by us")

    remote = factory.make(build)
    run_dz(remote, tmp_path / "work", rundir, signenv,
           "--push", "--yes", "--no-backup")

    out = run_git(remote, "log", "--format=%s|%an <%ae>|%cn <%ce>",
                  env=signenv)
    lines = dict(l.split("|", 1) for l in out.splitlines())
    assert lines["authored by us"] == \
        f"{NEW[0]} <{NEW[1]}>|{FOREIGN[0]} <{FOREIGN[1]}>"
    assert lines["committed by us"] == \
        f"{FOREIGN[0]} <{FOREIGN[1]}>|{NEW[0]} <{NEW[1]}>"


def test_stale_old_name_on_new_email(factory, rundir, tmp_path, signenv):
    """A commit already migrated to the new email but still carrying the old
    name: the name scan covers our NEW email too, so it gets fixed."""
    def build(src, f):
        f.commit(src, (OLD[0], NEW[1]), "half migrated")

    remote = factory.make(build)
    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert "PUSHED" in r.stdout
    out = run_git(remote, "log", "--format=%an <%ae>", env=signenv).strip()
    assert out == f"{NEW[0]} <{NEW[1]}>"


def test_multiple_old_emails_in_one_run(factory, rundir, tmp_path, signenv):
    def build(src, f):
        f.commit(src, OLD, "primary email")
        f.commit(src, (OLD[0], "jane.work@corp.example"), "work email")

    remote = factory.make(build)
    run_dz(remote, tmp_path / "work", rundir, signenv,
           "--old-email", "jane.work@corp.example",
           "--push", "--yes", "--no-backup")

    joined = "\n".join(log_lines(remote, signenv))
    assert OLD[1] not in joined
    assert "jane.work@corp.example" not in joined
    assert joined.count(f"{NEW[0]} <{NEW[1]}>") >= 2


def test_unicode_idents_and_verbatim_messages(factory, rundir, tmp_path,
                                              signenv):
    """Unicode names, multi-line messages with '#' lines, and an own tag
    created with --cleanup=verbatim must survive byte-for-byte."""
    msg = "unicode work\n\n# not a comment, keep me\n\ndaß één"

    def build(src, f):
        # unicode name variant: the name does not CONTAIN "Jane Legacy"
        # (é != e) so it stays; the old email still swaps
        f.commit(src, ("Jane Légacy \U0001f98a", OLD[1]), msg)
        tagmsg = src / ".." / "tagmsg"
        tagmsg.write_text("release\n\n# kept hash line\n")
        run_git(src, "tag", "-a", "--cleanup=verbatim", "-F", str(tagmsg),
                "v-verbatim", env=f.ident_env(OLD, "2021-01-01T12:00:00+09:00"))

    remote = factory.make(build)
    before_body = run_git(remote, "log", "-1", "--format=%B", "main",
                          env=signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert "all checks passed" in r.stdout
    # commit message byte-identical, ident half-rewritten
    assert run_git(remote, "log", "-1", "--format=%B", "main",
                   env=signenv) == before_body
    assert run_git(remote, "log", "-1", "--format=%an <%ae>", "main",
                   env=signenv).strip() == f"Jane Légacy \U0001f98a <{NEW[1]}>"
    # own tag re-signed, '#' line kept verbatim
    tag = run_git(remote, "cat-file", "tag", "v-verbatim", env=signenv)
    assert "# kept hash line" in tag
    assert f"tagger {NEW[0]} <{NEW[1]}>" in tag
    assert "SSH SIGNATURE" in tag


def test_reparented_foreign_commit_drops_stale_signature(factory, rundir,
                                                         tmp_path, signenv):
    """A signed foreign commit whose parent moved is re-created without the
    (now invalid) signature but otherwise byte-identical; a signed foreign
    commit with unmoved parents keeps its exact hash (and thus signature)."""
    def build(src, f):
        f.commit(src, FOREIGN, "signed foreign root", sign=True)
        f.commit(src, OLD, "our work")
        f.commit(src, FOREIGN, "signed foreign child", sign=True)

    remote = factory.make(build)
    root_before = sha_by_subject(remote, "signed foreign root", signenv)
    child_raw_before = run_git(
        remote, "cat-file", "commit",
        sha_by_subject(remote, "signed foreign child", signenv), env=signenv)
    assert "gpgsig" in child_raw_before  # sanity: it really was signed

    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")
    assert "all checks passed" in r.stdout

    assert sha_by_subject(remote, "signed foreign root", signenv) \
        == root_before  # untouched: hash and signature intact
    child_raw = run_git(
        remote, "cat-file", "commit",
        sha_by_subject(remote, "signed foreign child", signenv), env=signenv)
    assert "gpgsig" not in child_raw  # stale signature dropped
    assert f"author {FOREIGN[0]} <{FOREIGN[1]}>" in child_raw
    assert f"committer {FOREIGN[0]} <{FOREIGN[1]}>" in child_raw


def test_refs_with_slashes(factory, rundir, tmp_path, signenv):
    def build(src, f):
        f.commit(src, OLD, "slashed work")
        run_git(src, "branch", "feature/deep/x", env=f.env)
        run_git(src, "tag", "rel/1.0", env=f.env)  # lightweight

    remote = factory.make(build)
    run_dz(remote, tmp_path / "work", rundir, signenv,
           "--push", "--yes", "--no-backup")

    after = refs(remote, signenv)
    rewritten = sha_by_subject(remote, "slashed work", signenv)
    assert after["refs/heads/feature/deep/x"] == rewritten
    assert after["refs/tags/rel/1.0"] == rewritten
    assert after["refs/heads/main"] == rewritten
    assert OLD[1] not in "\n".join(log_lines(remote, signenv))


def test_own_tag_without_trailing_newline_resigns_cleanly(factory, rundir,
                                                          tmp_path, signenv):
    """hg-git style tags store their message WITHOUT a trailing newline.
    Naively re-signing glues the signature block onto the message's last
    line, which fails the message-preservation check and produces an
    unverifiable signature. The rewrite must complete the line instead."""
    def build(src, f):
        c1 = f.commit(src, OLD, "hg work")
        msgfile = src / ".." / "hgtagmsg"
        msgfile.write_bytes(b"Added tag pre_0.0.0-a for changeset 990674")
        run_git(src, "tag", "-a", "--cleanup=verbatim", "-F", str(msgfile),
                "pre_0.0.0-a", c1,
                env=f.ident_env(OLD, "2018-03-20T12:00:00+09:00"))

    remote = factory.make(build)
    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "all checks passed" in r.stdout
    tag = run_git(remote, "cat-file", "tag", "pre_0.0.0-a", env=signenv)
    assert "Added tag pre_0.0.0-a for changeset 990674" in tag
    assert "\n-----BEGIN SSH SIGNATURE-----" in tag  # on its own line
    assert f"tagger {NEW[0]} <{NEW[1]}>" in tag
    # the signature must actually verify (allowed_signers maps NEW's email)
    run_git(remote, "verify-tag", "pre_0.0.0-a", env=signenv)


def test_broken_name_as_email_ident_purged_via_flag(factory, rundir,
                                                    tmp_path, signenv):
    """hg-git can leave idents whose EMAIL field holds the author's NAME
    ('Jane Legacy <Jane Legacy>'). Such a value is accepted as --old-email
    (with a warning) and purged like any other."""
    def build(src, f):
        f.commit(src, (OLD[0], OLD[0]), "hg artifact")

    remote = factory.make(build)
    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--old-email", OLD[0], "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "does not look like an email address" in r.stdout  # the warning
    assert "PUSHED" in r.stdout
    out = run_git(remote, "log", "--format=%an <%ae>|%cn <%ce>",
                  env=signenv).strip()
    assert out == f"{NEW[0]} <{NEW[1]}>|{NEW[0]} <{NEW[1]}>"


def test_force_include_rewrites_picked_ident_completely(factory, signenv):
    """The [Y/n/s] force-include: a picked untouched ident is rewritten
    wholesale (new name + new email) even though the normal scan misses
    it, and only for the pair the user picked."""
    from dangerzone.checks import (RewriteSpec, matched_ident_set,
                                   planned_rewrites, untouched_idents)
    from dangerzone.gitops import snapshot
    from dangerzone.pipeline import _force_include

    remote = factory.make(
        lambda src, f: f.commit(src, (OLD[0], OLD[0]), "hg artifact"))
    spec = RewriteSpec(old_emails=(OLD[1],), new_email=NEW[1],
                       old_names=(OLD[0],), new_name=NEW[0])
    before = snapshot(remote)

    matched = matched_ident_set(before, spec)
    assert not planned_rewrites(before, spec, matched)  # scan misses it
    broken = (OLD[0], OLD[0])
    assert (broken, 2) in untouched_idents(before, spec, matched)

    spec, matched = _force_include(before, spec, [broken])
    plan = planned_rewrites(before, spec, matched)
    assert plan == {
        (f"{OLD[0]} <{OLD[0]}>", f"{NEW[0]} <{NEW[1]}>"):
        {"roles": {"author", "committer"}, "count": 2},
    }
    assert not untouched_idents(before, spec, matched)


def test_email_input_splitting():
    from dangerzone.cli import _split_emails
    assert _split_emails("a@x, b@y,  Jane Legacy") \
        == ["a@x", "b@y", "Jane Legacy"]
    assert _split_emails("a@x b@y") == ["a@x b@y"]  # comma is the ONLY separator
    assert _split_emails("  ") == []


def test_nested_own_tag_fails_safely(factory, rundir, tmp_path, signenv):
    """An own annotated tag pointing at another TAG is unsupported: the repo
    must fail loudly and the remote must stay untouched."""
    def build(src, f):
        c1 = f.commit(src, OLD, "own work")
        run_git(src, "tag", "-a", "-m", "level1", "t1", c1,
                env=f.ident_env(OLD, "2021-01-01T12:00:00+09:00"))
        run_git(src, "tag", "-a", "-m", "level2", "t2", "t1",
                env=f.ident_env(OLD, "2021-01-02T12:00:00+09:00"))

    remote = factory.make(build)
    before = refs(remote, signenv)

    r = run_dz(remote, tmp_path / "work", rundir, signenv, "--push", "--yes")

    assert r.returncode != 0
    assert "nested or non-commit tags" in r.stdout
    assert refs(remote, signenv) == before


def test_multi_repo_run_mixed_statuses(factory, rundir, tmp_path, signenv):
    """One run over three repos: one needing a rewrite, one clean, one
    empty. Each gets its correct status, the run exits 0."""
    dirty = factory.make(lambda src, f: f.commit(src, OLD, "ours"))
    clean = factory.make(lambda src, f: f.commit(src, FOREIGN, "not ours"))
    empty = factory.make(lambda src, f: None)
    clean_before = refs(clean, signenv)

    names = [f"acme/{p.name.removesuffix('.git')}" for p in
             (dirty, clean, empty)]
    r = run_dz_repos(names, dirty.parent, tmp_path / "work", rundir, signenv,
                     "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "PUSHED ✓ (remote verified)" in r.stdout
    assert "SKIPPED (already clean)" in r.stdout
    assert "SKIPPED (empty)" in r.stdout
    assert OLD[1] not in "\n".join(log_lines(dirty, signenv))
    assert refs(clean, signenv) == clean_before


def test_failing_repo_stops_noninteractive_run(factory, rundir, tmp_path,
                                               signenv):
    """Without a TTY a failed repo stops the run: repos queued after it must
    not be processed (their remotes stay untouched)."""
    good = factory.make(lambda src, f: f.commit(src, OLD, "ours"))
    good_before = refs(good, signenv)
    names = ["acme/does-not-exist",
             f"acme/{good.name.removesuffix('.git')}"]

    r = run_dz_repos(names, good.parent, tmp_path / "work", rundir, signenv,
                     "--push", "--yes", "--no-backup")

    assert r.returncode != 0
    assert "failure, stopping" in r.stdout
    assert refs(good, signenv) == good_before  # never reached


def test_long_history_chain(factory, rundir, tmp_path, signenv):
    """40 alternating commits: exactly half get new idents, the other half
    are re-hashed foreign descendants, and every check still passes."""
    def build(src, f):
        for i in range(40):
            ident = OLD if i % 2 else FOREIGN
            f.commit(src, ident, f"commit {i:02}",
                     date=f"2020-01-{(i % 28) + 1:02}T12:00:00+09:00")

    remote = factory.make(build)
    r = run_dz(remote, tmp_path / "work", rundir, signenv,
               "--push", "--yes", "--no-backup")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "all checks passed" in r.stdout
    new_authored = run_git(remote, "log", f"--author={NEW[1]}",
                           "--format=%H", env=signenv).splitlines()
    assert len(new_authored) == 20
    assert OLD[1] not in "\n".join(log_lines(remote, signenv))
