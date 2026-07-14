"""Per-repo pipeline (clone, scan, rewrite, diff, checks, push), fully
narrated step by step, and the preflight that validates the environment
before anything is touched."""

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

import questionary
from rich import box
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from .checks import (
    analyze,
    matched_ident_set,
    planned_rewrites,
    similar_emails,
    untouched_idents,
)
from .gitops import (
    GOOD_SIG,
    GitError,
    delete_refs,
    git,
    git_config_global,
    rewrite_history,
    rewrite_tags,
    run_stream,
    snapshot,
    update_refs,
    verify_remote,
)
from .render import (
    ask,
    ask_yn,
    ask_yns,
    console,
    die,
    okline,
    render_checks,
    render_diff,
    render_plan,
    render_untouched,
    step,
)


@dataclass
class Result:
    repo: str
    status: str = "?"
    ok: bool = True
    stats: dict = field(default_factory=dict)
    mirror: str = ""


def preflight(new_email, need_gh, base_env):
    rows = []

    v = git(None, "--version").strip()
    rows.append(("✓", "git", v))

    if need_gh:
        if not shutil.which("gh"):
            die("gh CLI not found. It is needed to list your repos "
                "(or pass repos explicitly with --repos)")
        r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        if r.returncode != 0:
            die("gh is not authenticated. Run [bold]gh auth login[/] first")
        rows.append(("✓", "gh", "authenticated"))

    key = git_config_global("user.signingkey")
    if not key:
        die("no global user.signingkey configured.\n"
            "Without an explicit signingkey the signer would be chosen from each "
            "commit's HISTORICAL ident and the rewrite would die.\n"
            "run: [bold]git config --global user.signingkey <KEY>[/] first")
    fmt = git_config_global("gpg.format") or "openpgp"
    keyshort = f"{key[:40]}…" if len(key) > 40 else key
    rows.append(("✓", "signing config", f"format={fmt}, key={keyshort}"))

    # test-sign a throwaway commit with the NEW email: catches a locked
    # gpg-agent / missing ssh-agent key HERE instead of mid-rewrite
    tmp = tempfile.mkdtemp(prefix="dz-preflight.")
    verify_ok, sig = False, "?"
    try:
        git(tmp, "init", "-q", ".", env=base_env)
        try:
            git(tmp, "-c", "user.name=dangerzone preflight",
                "-c", f"user.email={new_email}",
                "commit", "--allow-empty", "-S", "-m", "dangerzone signing preflight",
                env=base_env)
        except GitError as e:
            hint = (
                "the ssh-agent must hold the private key for user.signingkey "
                "(check: ssh-add -L)"
                if fmt == "ssh"
                else "gpg-agent must be able to sign non-interactively "
                     "(cache the passphrase or use a key without one)"
            )
            die(f"signing test FAILED. Most likely cause: {escape(hint)}\n\n"
                f"{escape(str(e))}")
        sig = git(tmp, "log", "-1", "--format=%G?", env=base_env).strip()
        verify_ok = sig in GOOD_SIG
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    rows.append(("✓", "signing test", "signed a test commit OK"))

    if verify_ok:
        rows.append(("✓", "signature verification", f"works locally (%G? = {sig})"))
    else:
        detail = (
            f"a test commit signs but does NOT verify locally (%G? = {sig}). "
            "Signature checks degrade to presence-only and the %G? column in "
            "the before/after log will not show G"
        )
        if fmt == "ssh":
            asf = git_config_global("gpg.ssh.allowedSignersFile")
            if not asf:
                detail += ("\nfix: git config --global gpg.ssh.allowedSignersFile "
                           "~/.ssh/allowed_signers")
            else:
                p = Path(os.path.expanduser(asf))
                try:
                    content = p.read_text(errors="replace")
                except OSError:
                    content = None
                if content is None:
                    detail += f"\nfix: {asf} does not exist or is unreadable"
                elif "PRIVATE KEY" in content:
                    detail += (
                        f"\n[bold red]{asf} contains a PRIVATE key block. "
                        f"It must hold PUBLIC keys[/], one per line:\n"
                        f"  {new_email} <public key>"
                    )
                elif new_email not in content:
                    detail += (
                        f"\nfix: add a line to {asf}:\n"
                        f"  {new_email} <public key from user.signingkey>"
                    )
        rows.append(("⚠", "signature verification", detail))

    t = Table(box=box.SIMPLE_HEAD, title="preflight", title_style="bold")
    t.add_column("", width=2)
    t.add_column("check", style="bold")
    t.add_column("result")
    for mark, name, detail in rows:
        style = "bold green" if mark == "✓" else "yellow"
        t.add_row(Text(mark, style=style), name, detail)
    console.print(t)
    return verify_ok


def _set_archived(repo, archived):
    """Flip a repo's archived flag via the REST API (never prompts).
    Returns (ok, error text)."""
    r = subprocess.run(
        ["gh", "api", "-X", "PATCH", f"repos/{repo}",
         "-F", f"archived={'true' if archived else 'false'}"],
        capture_output=True, text=True,
    )
    return r.returncode == 0, r.stderr.strip()


def _force_include(before, spec, picked):
    """Extend the per-repo spec so every picked (name, email) ident is
    rewritten COMPLETELY (new name + new email). The email is matched like
    an extra old email (so 'Name <Name>' hg artifacts work too); the pair
    itself is force-added to the matched set so the name changes even when
    the name scan would not have caught it."""
    extra = tuple(em for _, em in picked
                  if em.lower() != spec.new_email.lower())
    spec = replace(spec, old_emails=tuple(
        dict.fromkeys(spec.old_emails + extra)))
    return spec, matched_ident_set(before, spec) | set(picked)


def process_repo(repo, url, workdir, spec, args, verify_ok, base_env,
                 interactive, repo_meta=None):
    name = repo.rsplit("/", 1)[-1]
    dst = workdir / f"{name}.git"
    res = Result(repo=repo, mirror=str(dst))
    total = 9 if args.push else 8
    confirms = interactive and not args.yes

    if dst.exists():
        console.print(
            f"[dim]note: removing the stale mirror of an earlier run "
            f"({escape(str(dst))}). Re-cloning fresh is how an aborted run "
            "resumes[/]"
        )
        shutil.rmtree(dst)

    step(1, total, f"mirror-clone {url}",
         "a complete local copy of every branch, tag and commit; "
         "the remote is only read in this step, never modified")
    with console.status(f"[bold]{escape(repo)}[/] · cloning…") as status:
        run_stream(["git", "clone", "--mirror", url, str(dst)],
                   None, base_env, status, f"{repo}: clone")
    okline(f"cloned to {escape(str(dst))}")

    step(2, total, "drop GitHub's read-only refs/pull/*",
         "PR head/merge refs are generated by GitHub: they cannot be pushed "
         "back and must be excluded from the rewrite")
    n_pull = delete_refs(dst, "refs/pull")
    okline(f"{n_pull} pull-request ref(s) dropped from the local mirror")

    if git(dst, "rev-list", "--all", "--count").strip() == "0":
        okline("repo has no commits, nothing to do")
        res.status = "SKIPPED (empty)"
        return res

    step(3, total, "snapshot the repo BEFORE the rewrite",
         "records every commit ident, date, tree, parent list, ref and tag, "
         "plus the log view. Every later comparison and sanity check runs "
         "against this")
    before = snapshot(dst)
    okline(f"{len(before.commits)} commits, {len(before.heads)} branches, "
           f"{len(before.tags)} tags recorded")

    step(4, total, "scan for identities to rewrite",
         "emails match case-insensitively; names match when they "
         "CONTAIN one of the old names (case-insensitive) AND the ident "
         "carries one of YOUR emails (old or new) — someone else's commit "
         "with a matching name is left alone. The whole name field is then "
         "replaced")

    # emails that are not an exact (case-insensitive) match but plausibly
    # deliver to the same mailbox as an old email: dots in the local part,
    # +tags, googlemail == gmail. The user decides per repo; without a TTY
    # they are only reported
    similar = similar_emails(before, spec)
    if similar:
        if confirms:
            console.print(
                "[yellow]similar emails found:[/] they are NOT matched by "
                "your old emails but may be the same mailbox")
            picked = ask(questionary.checkbox(
                f"Select which of these to ALSO purge in {repo} "
                "(replaced by the new email like an old email):",
                choices=[
                    questionary.Choice(f"{em}  ({n} ident(s))", value=em)
                    for em, n in similar
                ],
            ))
            if picked:
                spec = replace(spec,
                               old_emails=spec.old_emails + tuple(picked))
        else:
            console.print(
                "[yellow]note:[/] similar email(s) found but NOT purged "
                "(no TTY to ask): "
                + ", ".join(f"{escape(em)} ({n})" for em, n in similar)
                + " — add them with --old-email if they are yours")

    matched = matched_ident_set(before, spec)
    plan = planned_rewrites(before, spec, matched)
    render_plan(plan)

    if not plan:
        okline("nothing in this repo matches the old identity. Stopping here: "
               "no rewrite, no checks, no push")
        res.status = "SKIPPED (already clean)"
        return res

    untouched = untouched_idents(before, spec, matched)
    render_untouched(untouched)

    while confirms:
        answer = ask_yns(
            f"Apply exactly these rewrites to the LOCAL mirror of {repo}? "
            "(nothing is pushed in this step; s: force-include untouched "
            "idents for this repo)")
        if answer == "y":
            break
        if answer == "n":
            res.status = "DECLINED (mirror cloned but untouched)"
            return res
        if not untouched:
            console.print("[yellow]no untouched idents left to include[/]")
            continue
        picked = ask(questionary.checkbox(
            "Select idents to rewrite COMPLETELY (new name + new email), "
            "in THIS repo only:",
            choices=[
                questionary.Choice(f"{nm} <{em}>  ({n} use(s))",
                                   value=(nm, em))
                for (nm, em), n in untouched
            ],
        ))
        if picked:
            spec, matched = _force_include(before, spec, picked)
            plan = planned_rewrites(before, spec, matched)
            render_plan(plan)
            untouched = untouched_idents(before, spec, matched)
            render_untouched(untouched)

    # push mode: keep a pristine copy of the mirror BEFORE anything is
    # rewritten, so the remote can be restored after a bad push with
    #   git -C backups/OWNER/NAME.git push --mirror <url>
    # (refs/pull/* are already dropped, but those are read-only on GitHub's
    # side and could never be restored by a push anyway)
    if args.push and args.backup:
        bdst = Path.cwd() / "backups" / f"{repo}.git"
        if bdst.exists():
            okline(f"pre-rewrite backup already exists at "
                   f"{escape(str(bdst))}, keeping the OLDER one (it predates "
                   "this run; delete it manually to refresh)")
        else:
            bdst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(dst, bdst)
            okline(f"pristine mirror backed up to {escape(str(bdst))} "
                   "(--no-backup to disable)")

    step(5, total, "rewrite history (commit by commit, oldest first)",
         "matched commits are re-created with the new identity and a fresh "
         "signature; commits whose parents moved are re-created "
         "byte-identical apart from the parent links; every other commit "
         "keeps its exact object, hash and signature")
    with console.status(f"[bold]{escape(repo)}[/] · rewriting…") as status:
        mapping = rewrite_history(
            dst, before, spec, matched, base_env,
            progress=lambda i, n: status.update(
                f"[bold]{escape(repo)}[/] · rewriting commit {i}/{n}"),
        )
        moved = update_refs(dst, before, mapping)
    recreated = sum(1 for old, new in mapping.items() if old != new)
    okline(f"{recreated} commit(s) re-created, {moved} branch and "
           "lightweight-tag ref(s) repointed")

    step(6, total, "tag surgery",
         "annotated tags YOU created are re-signed with the new identity, "
         "keeping the tagger date and message; foreign annotated tags are "
         "only touched (retargeted, signature dropped) when their target "
         "commit moved")
    retargeted, resigned = rewrite_tags(dst, before, spec, matched,
                                        mapping, base_env)
    okline(f"{len(resigned)} of your tag(s) re-signed, "
           f"{len(retargeted)} foreign tag(s) retargeted, "
           "all other tags untouched")

    step(7, total, "snapshot AFTER, then review the before ⇄ after log",
         "2 lines per commit: hash/subject/date/signature, then the author "
         "ident (plus the committer ident when it differs). Lines marked ≠ "
         "differ. Expect new hashes, idents and signatures on your commits "
         "and byte-identical everything else")
    after = snapshot(dst)
    render_diff(before.lg, after.lg, args.log_lines, dst)

    if confirms:
        go = ask(questionary.confirm(
            "Review the before ⇄ after above: does it look correct? "
            "(the sanity checks run next; nothing has been pushed)",
            default=True,
        ))
        if not go:
            res.status = "DIFF REJECTED by you (mirror kept, nothing pushed)"
            res.ok = False
            return res

    step(8, total, "sanity checks",
         "the rewritten mirror must prove, against the BEFORE snapshot, that "
         "exactly the planned idents changed and nothing else did")
    checks, stats = analyze(dst, before, after, spec, matched, verify_ok)
    res.stats = stats
    if not render_checks(checks):
        res.status, res.ok = "CHECKS FAILED", False
        return res

    if not args.push:
        res.status = "OK (dry run, nothing pushed)"
        okline("dry run for this repo complete")
        return res

    archived = bool(repo_meta and repo_meta.get("isArchived"))
    step(9, total, "force-push + verify remote",
         "overwrites ALL branches and tags on the remote with the rewritten "
         "history, then re-reads the remote refs and compares every one "
         "against the local mirror"
         + (". This repo is ARCHIVED (read-only on GitHub): it is "
            "unarchived just before the push and re-archived right after"
            if archived else ""))
    if confirms:
        go = ask_yn(
            f"FORCE-PUSH {repo} now? "
            f"({stats['rewritten']} rewritten commits, {stats['branches']} "
            f"branches, {stats['tags']} tags. This permanently rewrites the "
            "remote history"
            + ("; the archived repo is unarchived for the push and "
               "re-archived after" if archived else "")
            + ")"
        )
        if not go:
            res.status = "PUSH DECLINED (mirror kept)"
            return res

    if archived:
        ok, err = _set_archived(repo, False)
        if not ok:
            console.print(f"[bold red]unarchiving failed[/] (it needs admin "
                          f"permission on the repo):\n{escape(err)}")
            res.status, res.ok = "UNARCHIVE FAILED (nothing pushed)", False
            return res
        okline("repo temporarily unarchived (GitHub rejects pushes to "
               "archived repos)")

    try:
        with console.status(f"[bold]{escape(repo)}[/] · pushing…") as status:
            run_stream(["git", "push", "--force", "--all", url], dst, base_env,
                       status, f"{repo}: push branches")
            run_stream(["git", "push", "--force", "--tags", url], dst, base_env,
                       status, f"{repo}: push tags")
            status.update(f"[bold]{escape(repo)}[/] · verifying remote…")
            bad = verify_remote(dst, url, after)
    finally:
        if archived:
            ok, err = _set_archived(repo, True)
            if ok:
                okline("repo re-archived")
            else:
                console.print(
                    f"[bold red]re-archiving failed, {escape(repo)} is left "
                    f"UNARCHIVED:[/]\n{escape(err)}\n"
                    f"re-archive it manually: gh repo archive {escape(repo)}")

    if bad:
        res.status, res.ok = "PUSHED, REMOTE VERIFY FAILED", False
        for b in bad[:10]:
            console.print(f"[bold red]remote mismatch:[/] {escape(b)}")
        return res

    okline("remote verified: every branch and tag matches the rewritten mirror")
    res.status = "PUSHED ✓ (remote verified)"
    return res
