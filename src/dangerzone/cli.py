"""Argument parsing, the interactive wizard, repo listing/selection,
confirmations and the main flow. Every flag is optional: anything missing is
asked interactively, step by step."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import questionary
from rich.markup import escape
from rich.panel import Panel

from . import __doc__ as PKG_DOC
from .checks import RewriteSpec
from .gitops import GitError
from .pipeline import Result, preflight, process_repo
from .render import (
    ask,
    console,
    contract,
    die,
    final_summary,
    intro,
    repo_url,
    save_report,
    show_plan,
)


def build_parser():
    p = argparse.ArgumentParser(
        prog="dangerzone",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=PKG_DOC,
        epilog=(
            "Run with no flags for the fully guided interactive mode.\n"
            "Flags pre-answer the corresponding questions:\n\n"
            "  uv run dangerzone\n"
            "  uv run dangerzone --old-email old@x.com --new-email new@y.com\n"
            "  uv run dangerzone --old-email old@x.com --new-email new@y.com \\\n"
            "      --old-name 'Old Name' --new-name 'New Name' --push\n"
        ),
    )
    p.add_argument("--old-email", dest="old_emails", metavar="EMAIL",
                   action="append",
                   help="email to purge; case-insensitive match (repeatable)")
    p.add_argument("--new-email", metavar="EMAIL",
                   help="replacement email; rewritten commits/tags are signed with it")
    p.add_argument("--old-name", dest="old_names", metavar="NAME", action="append",
                   help="scan for this name: an author/committer/tagger name that "
                        "CONTAINS it (case-insensitive) is replaced entirely by "
                        "--new-name, but only on idents carrying one of YOUR "
                        "emails (--old-email or --new-email); other people's "
                        "commits are never touched (repeatable)")
    p.add_argument("--new-name", metavar="NAME",
                   help="replacement for every name matched by --old-name")
    p.add_argument("--user", metavar="LOGIN",
                   help="list repos owned by this account or organization only "
                        "(default: every repo gh's active account can push to, "
                        "including its organizations')")
    p.add_argument("--repos", nargs="+", metavar="OWNER/NAME",
                   help="skip the interactive picker and gh listing; use these repos")
    p.add_argument("--all", action="store_true",
                   help="select every listed repo without the interactive picker")
    p.add_argument("--push", action="store_true", default=None,
                   help="force-push each repo whose checks pass (default: dry run; "
                        "in interactive mode you are asked)")
    p.add_argument("--yes", action="store_true",
                   help="skip the per-repo confirmations and the typed confirmation "
                        "(for non-interactive use; combine with --push deliberately)")
    p.add_argument("--work-dir", type=Path, metavar="DIR",
                   help="where mirrors are cloned (default: a fresh temp dir); "
                        "re-using it resumes an aborted run by re-cloning per repo")
    p.add_argument("--no-backup", dest="backup", action="store_false",
                   help="skip the pre-rewrite backups. By default, before a "
                        "repo's mirror is rewritten in push mode, a pristine "
                        "copy is kept under ./backups/OWNER/NAME.git "
                        "(restore with: git -C <backup> push --mirror <url>)")
    p.add_argument("--keep-mirrors", action="store_true",
                   help="keep every local mirror (default: each repo's mirror "
                        "is deleted right after it is processed to save disk "
                        "space, except when it failed or you declined a step)")
    p.add_argument("--log-lines", type=int, default=80, metavar="N",
                   help="max lines per side in the before/after log "
                        "(0 = unlimited, default 80)")
    p.add_argument("--limit", type=int, default=1000,
                   help="max repos to list from GitHub (default 1000)")
    p.add_argument("--url-template", default="git@github.com:{repo}.git",
                   metavar="TPL",
                   help="advanced: remote URL pattern; {repo}=owner/name, {name}=name "
                        "(useful for testing against local bare repos)")
    return p


def _split_emails(raw):
    """Comma-separated, comma ONLY: values with spaces (a broken
    'Name <Name>' ident's email field) must survive as one token."""
    return [t.strip() for t in raw.split(",") if t.strip()]


def _valid_emails(raw):
    return bool(_split_emails(raw))


def wizard(args):
    """Ask, step by step, for anything the flags did not provide."""
    console.print(Panel(
        "Guided setup: answer a few questions to configure the rewrite.\n"
        "Flags can pre-answer any of these (see --help). Nothing is touched\n"
        "until you have seen the full configuration and confirmed it.",
        title="[bold cyan]setup[/]", border_style="cyan",
    ))

    if not args.old_emails:
        raw = ask(questionary.text(
            "Old email(s) to purge (case-insensitive; comma-separated; "
            "a value without @ is fine and is matched against broken "
            "ident email fields like 'Name <Name>'):",
            validate=lambda s: _valid_emails(s)
            or "enter one or more email addresses (comma-separated)",
        ))
        args.old_emails = _split_emails(raw)

    if not args.new_email:
        args.new_email = ask(questionary.text(
            "New email (rewritten commits and tags are signed as this identity):",
            validate=lambda s: ("@" in s and " " not in s.strip())
            or "that does not look like an email address",
        )).strip()

    if args.old_names is None and args.new_name is None:
        console.print(
            "[dim]Name scan: if a commit's author/committer (or a tag's tagger) "
            "name CONTAINS the old name (case-insensitive) AND the ident "
            "carries one of your emails (old or new), the whole name field "
            "is replaced with the new name. Someone else's commit with a "
            "matching name is never touched. Every matched identity is shown "
            "to you per repo, and confirmed, before anything is rewritten.[/]"
        )
        if ask(questionary.confirm(
            "Also scan for an old NAME and replace it?", default=False,
        )):
            raw = ask(questionary.text(
                "Old name(s) to scan for (separate several with commas):",
                validate=lambda s: bool(s.strip()) or "enter at least one name",
            ))
            args.old_names = [n.strip() for n in raw.split(",") if n.strip()]
            args.new_name = ask(questionary.text(
                "New name (replaces the WHOLE name field on every match):",
                validate=lambda s: bool(s.strip()) or "enter a name",
            )).strip()

    if args.push is None:
        args.push = ask(questionary.select(
            "How should this run?",
            choices=[
                questionary.Choice(
                    "dry run: rewrite local mirrors, show every diff and every "
                    "check, push NOTHING (recommended first)", value=False),
                questionary.Choice(
                    "PUSH: after per-repo checks AND another explicit "
                    "confirmation, force-push the rewritten history", value=True),
            ],
        ))


def validate(args):
    args.old_emails = list(dict.fromkeys(args.old_emails or []))
    args.old_names = list(dict.fromkeys(args.old_names or []))

    if not args.old_emails or not args.new_email:
        die("missing --old-email / --new-email "
            "(running without a TTY requires them as flags)")
    if " " in args.new_email or "@" not in args.new_email:
        die(f"'{escape(args.new_email)}' does not look like an email address")
    for e in args.old_emails:
        if " " in e or "@" not in e:
            console.print(
                f"[yellow]warning:[/] old email '{escape(e)}' does not look "
                "like an email address. It is still matched (exact, "
                "case-insensitive) against ident email FIELDS, which is "
                "exactly right for broken idents like 'Name <Name>' left "
                "behind by hg-git imports"
            )
    if args.new_email.lower() in (e.lower() for e in args.old_emails):
        die("the new email must differ from every old email "
            "(emails match case-insensitively)")

    if args.old_names and not args.new_name:
        die("--old-name needs --new-name (the replacement)")
    if args.new_name and not args.old_names:
        die("--new-name needs at least one --old-name to scan for")
    for n in args.old_names:
        if not n.strip():
            die("--old-name must not be empty")
        if n.lower() in args.new_name.lower():
            die(f"the new name '{escape(args.new_name)}' still CONTAINS the old "
                f"name '{escape(n)}', so the old name would survive the rewrite")
        if len(n) < 4:
            console.print(
                f"[yellow]warning:[/] old name '{escape(n)}' is very short. "
                "The scan only touches idents carrying one of your emails, "
                "but do inspect every repo's 'planned identity rewrites' "
                "table carefully"
            )
    if args.repos and args.all:
        die("--repos and --all are mutually exclusive")


def _repo_query(with_login, emails):
    owner = 'repositoryOwner(login: $login)' if with_login else "viewer"
    decl = ", $login: String!" if with_login else ""
    # default (viewer) mode also lists repos owned by the account's
    # organizations; --user pins one owner (a account or an org) instead
    affil = ("ownerAffiliations: OWNER" if with_login
             else "affiliations: [OWNER, ORGANIZATION_MEMBER], "
                  "ownerAffiliations: [OWNER, ORGANIZATION_MEMBER]")
    # server-side count of default-branch commits AUTHORED with one of our
    # emails: a cheap pre-check that saves cloning repos we never touched.
    # It misses committer-only idents and other branches, so it only drives
    # the picker's default selection, never a hard skip
    email_list = ", ".join(json.dumps(e) for e in emails)
    # 25/page: the nested history scan is expensive and GitHub 502s on
    # bigger pages
    return f"""
query($endCursor: String{decl}) {{
  {owner} {{
    repositories(first: 25, after: $endCursor, {affil},
                 isFork: false,
                 orderBy: {{field: UPDATED_AT, direction: ASC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        nameWithOwner pushedAt updatedAt isPrivate isArchived diskUsage
        forkCount viewerPermission
        prsAll: pullRequests {{ totalCount }}
        prsOpen: pullRequests(states: OPEN) {{ totalCount }}
        defaultBranchRef {{ target {{ ... on Commit {{
          mine: history(author: {{emails: [{email_list}]}}) {{ totalCount }}
        }} }} }}
      }}
    }}
  }}
}}"""


# permissions that allow pushing (rewriting) a repo
PUSH_PERMISSIONS = {"ADMIN", "MAINTAIN", "WRITE"}


def fetch_repos(user, limit, emails):
    """List the source (non-fork) repos the account can push to — its own
    and its organizations', archived included — with the counts that matter
    to this tool: forks and PRs keep the old history alive on GitHub's side,
    and the number of default-branch commits authored with one of `emails`
    (the pre-check that drives the picker's default selection).

    Ordered oldest-updated first. The github.com repositories tab sorts by
    'last updated' (the ?sort=updated recency, bumped by pushes as well as
    metadata changes), so force-pushing in ascending order of that timestamp
    keeps the repos' relative order in the web UI."""
    path = (".data.repositoryOwner.repositories.nodes[]" if user
            else ".data.viewer.repositories.nodes[]")
    cmd = ["gh", "api", "graphql", "--paginate",
           "-f", f"query={_repo_query(bool(user), emails)}", "--jq", path]
    if user:
        cmd += ["-F", f"login={user}"]
    with console.status(
        "[bold]loading repositories from GitHub…[/] (slow: every repo's "
        "default branch is checked server-side for commits authored with "
        "your emails)"
    ):
        r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"listing repos via gh failed:\n{escape(r.stderr.strip())}")
    repos, no_push = [], 0
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        n = json.loads(line)
        if n.get("viewerPermission") not in PUSH_PERMISSIONS:
            no_push += 1
            continue
        n["prTotal"] = n.pop("prsAll")["totalCount"]
        n["prOpen"] = n.pop("prsOpen")["totalCount"]
        tgt = (n.pop("defaultBranchRef", None) or {}).get("target") or {}
        n["myCommits"] = (tgt.get("mine") or {}).get("totalCount", 0)
        repos.append(n)
    if no_push:
        console.print(f"[dim]{no_push} repo(s) hidden: your permission there "
                      "is below write, so a push would be rejected[/]")
    repos.sort(key=lambda x: (x.get("updatedAt") or "", x.get("pushedAt") or ""))
    return repos[:limit]


def select_repos(repos):
    choices = [
        questionary.Choice(
            title=f"{r['nameWithOwner']:<40} "
                  f"you:{r.get('myCommits', 0):<5} "
                  f"updated {(r.get('updatedAt') or '?')[:10]}  "
                  f"{'private' if r.get('isPrivate') else 'public '}  "
                  f"{(r.get('viewerPermission') or '?').lower():<8}  "
                  f"{'ARCHIVED' if r.get('isArchived') else ' ' * 8}  "
                  f"{r.get('diskUsage') or 0:>7} KB  "
                  f"forks:{r.get('forkCount', 0):<3} "
                  f"PRs:{r.get('prOpen', 0)} open/{r.get('prTotal', 0)}",
            value=r["nameWithOwner"],
            checked=r.get("myCommits", 0) > 0,
        )
        for r in repos
    ]
    picked = ask(questionary.checkbox(
        "Select the repos to rewrite. 'you:N' counts default-branch commits "
        "AUTHORED with one of your emails; repos where that is 0 start "
        "unselected. The pre-check misses committer-only idents and other "
        "branches, so select doubtful repos anyway: the per-repo scan is "
        "authoritative and skips clean repos untouched. Repos are listed and "
        "processed oldest-updated first, so GitHub's 'last updated' ordering "
        "survives the pushes. Forks and PRs keep the OLD history alive on "
        "GitHub's side, so watch those columns:",
        choices=choices,
        instruction="(space: toggle · a: all · i: invert · enter: confirm · "
                    "ctrl-c: abort)",
    ))
    order = [r["nameWithOwner"] for r in repos]
    pickset = set(picked)
    return [n for n in order if n in pickset]


def decide_repo_list(args):
    """Returns (selected repo names in processing order, metadata by name)."""
    if args.repos:
        selected = []
        for r in args.repos:
            if "/" in r:
                selected.append(r)
            elif args.user:
                selected.append(f"{args.user}/{r}")
            else:
                die(f"'{escape(r)}': use OWNER/NAME or pass --user")
        return list(dict.fromkeys(selected)), {}

    repos = fetch_repos(args.user, args.limit,
                        args.old_emails + [args.new_email])
    if not repos:
        die("no repos found (forks and repos without write permission "
            "are excluded)")
    meta = {r["nameWithOwner"]: r for r in repos}
    console.print(
        f"[bold]{len(repos)}[/] source repos found, archived and org repos "
        "with write access included (forks excluded)"
    )
    console.print(
        "[yellow]warning:[/] only repos with DEFAULT-BRANCH commits authored "
        "with one of your emails start selected. Commits on other branches, "
        "in tags, or where you are only the committer are NOT pre-detected: "
        "select such repos manually; the local scan then finds them "
        "reliably\n"
    )
    selected = (
        [r["nameWithOwner"] for r in repos] if args.all
        else select_repos(repos)
    )
    return selected, meta


def confirm_start(args, selected, interactive):
    """The final gate before any repo is processed."""
    if not interactive:
        return
    if args.push and not args.yes:
        owners = list(dict.fromkeys(n.split("/")[0] for n in selected))
        console.print(
            f"[bold red]PUSH MODE:[/] the history of [bold]{len(selected)}[/] "
            f"repo(s) across [bold]{len(owners)}[/] account(s) will be "
            "rewritten on the remote. Confirm every affected account:"
        )
        for owner in owners:
            n = sum(1 for s in selected if s.split("/")[0] == owner)
            typed = ask(questionary.text(
                f"Type '{owner}' to confirm rewriting its {n} repo(s):"
            ))
            if typed != owner:
                die("confirmation did not match, nothing was done")
    elif not args.push:
        if not ask(questionary.confirm(
            f"Proceed with the DRY RUN on {len(selected)} repo(s)? "
            "(local rewrite only, nothing is pushed)", default=True,
        )):
            die("aborted, nothing was done")


def run():
    args = build_parser().parse_args()
    base_env = os.environ.copy()
    interactive = sys.stdin.isatty() and sys.stdout.isatty()

    intro()

    if interactive:
        wizard(args)
    elif args.push is None:
        args.push = False
    validate(args)

    if not interactive:
        if not (args.repos or args.all):
            die("no TTY: pass --repos or --all "
                "(the interactive picker needs a terminal)")
        if args.push and not args.yes:
            die("no TTY: --push needs --yes when confirmations cannot be asked")

    spec = RewriteSpec(
        old_emails=tuple(args.old_emails),
        new_email=args.new_email,
        old_names=tuple(args.old_names),
        new_name=args.new_name or "",
    )
    contract(args)

    verify_ok = preflight(spec.new_email, need_gh=not args.repos,
                          base_env=base_env)

    selected, meta = decide_repo_list(args)
    if not selected:
        die("nothing selected")
    owners = {}
    for name in selected:
        o = name.split("/")[0]
        owners[o] = owners.get(o, 0) + 1
    console.print(
        f"[bold]{len(selected)}[/] repo(s) selected across "
        f"[bold]{len(owners)}[/] account(s)/org(s): "
        + ", ".join(f"[bold]{escape(o)}[/]: {c}"
                    for o, c in sorted(owners.items(), key=lambda x: -x[1]))
        + "\n"
    )
    show_plan(selected, meta, args)
    confirm_start(args, selected, interactive)

    workdir = args.work_dir or Path(tempfile.mkdtemp(prefix="dangerzone."))
    workdir.mkdir(parents=True, exist_ok=True)

    results = []
    for i, repo in enumerate(selected):
        console.rule(f"[bold]{escape(repo)}[/]  ({i + 1}/{len(selected)})")
        url = repo_url(args.url_template, repo)
        try:
            res = process_repo(
                repo, url, workdir, spec, args, verify_ok, base_env,
                interactive, meta.get(repo, {})
            )
        except GitError as e:
            res = Result(repo=repo, status="ERROR", ok=False,
                         mirror=str(workdir / f"{repo.rsplit('/', 1)[-1]}.git"))
            console.print(Panel(escape(str(e)), border_style="red",
                                title=f"[red]{escape(repo)} failed[/]"))
        # mirrors eat disk fast across hundreds of repos: drop each one as
        # soon as it is done. Failed / declined / rejected repos keep theirs
        # for inspection (their status says so)
        keep = (args.keep_mirrors or not res.ok
                or "DECLINED" in res.status or "REJECTED" in res.status)
        if res.mirror and not keep:
            shutil.rmtree(res.mirror, ignore_errors=True)
            res.mirror = ""
            console.print("[dim]local mirror deleted to save disk space "
                          "(--keep-mirrors to keep them)[/]")
        results.append(res)
        console.print(f"\n[bold]{escape(repo)}[/] → {res.status}\n")

        if not res.ok and i + 1 < len(selected):
            if interactive:
                if not ask(questionary.confirm(
                    f"{repo} did not complete ({res.status}). Continue with "
                    f"the remaining {len(selected) - i - 1} repo(s)?",
                    default=False,
                )):
                    console.print("[red]stopping here[/]")
                    console.print(
                        f"[dim]{len(selected) - i - 1} repo(s) were not "
                        "processed; re-run to resume, the pipeline is "
                        "idempotent[/]"
                    )
                    break
            else:
                console.print("[red]failure, stopping. Re-run to resume; "
                              "the pipeline is idempotent[/]")
                break

    console.rule()
    final_summary(results, workdir, args.push, meta)
    console.print("full run report: [bold]report.log[/] (in the current "
                  "directory)")
    sys.exit(0 if all(r.ok for r in results) else 1)


def main():
    try:
        run()
    except KeyboardInterrupt:
        print("\naborted, nothing further was done", file=sys.stderr)
        sys.exit(130)
    finally:
        # the full transcript, on every exit path (success, die(), ctrl-c)
        save_report()


if __name__ == "__main__":
    main()
