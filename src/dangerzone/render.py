"""Terminal input/output: step narration, prompts, the side-by-side diff,
the planned-rewrites table, the checks table, banners and summary tables."""

import re
import sys
from pathlib import Path

import questionary
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

console = Console(highlight=False, record=True)


def save_report(path="report.log"):
    """Dump the full run transcript (everything printed so far) to a file.
    Called on every exit path, including die() and ctrl-c."""
    try:
        Path(path).write_text(console.export_text(clear=False))
    except OSError:
        pass


def die(msg):
    console.print(Panel(msg, border_style="red", title="aborted"))
    sys.exit(2)


def ask(q):
    """Run a questionary prompt; ctrl-c / EOF aborts the whole program
    instead of silently counting as an answer."""
    ans = q.ask()
    if ans is None:
        die("aborted, nothing further was done")
    return ans


def ask_yns(message):
    """Y/n/s: enter or y proceeds, n declines, s opens the force-include
    selection. Returns 'y', 'n' or 's'."""
    raw = ask(questionary.text(
        f"{message} [Y/n/s]:",
        validate=lambda t: t.strip().lower()
        in ("", "y", "yes", "n", "no", "s", "select")
        or "y(es), n(o), or s to select untouched idents to force-include",
    ))
    low = raw.strip().lower()
    if low in ("s", "select"):
        return "s"
    return "y" if low in ("", "y", "yes") else "n"


def ask_yn(message):
    """A y/n question with NO default: enter alone is not an answer, the
    user must type y(es) or n(o). For the gates where a reflexive enter
    must never count as consent."""
    raw = ask(questionary.text(
        f"{message} [y/n]:",
        validate=lambda s: s.strip().lower() in ("y", "yes", "n", "no")
        or "type y or n",
    ))
    return raw.strip().lower() in ("y", "yes")


def repo_url(template, repo):
    try:
        return template.format(repo=repo, name=repo.rsplit("/", 1)[-1])
    except (KeyError, IndexError):
        die(f"invalid --url-template '{escape(template)}': only {{repo}} and "
            "{{name}} are supported")


def step(k, total, title, explain=""):
    """Narrate one pipeline step so the user always knows what is happening
    and why."""
    console.print(f"\n[bold cyan]step {k}/{total}[/] · [bold]{escape(title)}[/]")
    if explain:
        console.print(f"[dim]{escape(explain)}[/]")


def okline(text):
    console.print(f"[green]✓[/] {text}")


def render_plan(plan):
    """The exact identity changes about to be applied. The user confirms
    THIS table before the local rewrite starts."""
    if not plan:
        okline("no commit or tag in this repo matches the old identity")
        return
    t = Table(
        box=box.SIMPLE_HEAD, title="planned identity rewrites", title_style="bold",
        border_style="yellow",
    )
    t.add_column("current ident (will disappear)", style="red")
    t.add_column("", width=1)
    t.add_column("new ident", style="green")
    t.add_column("as")
    t.add_column("uses", justify="right")
    for (old, new), e in sorted(plan.items()):
        t.add_row(escape(old), "→", escape(new), "/".join(sorted(e["roles"])),
                  str(e["count"]))
    console.print(t)
    console.print(
        "[dim]check the left column carefully: a too-generic old name would "
        "show OTHER PEOPLE's identities here[/]"
    )


def render_untouched(rows, limit=30):
    """Every ident the rewrite leaves alone: the counterpart to the plan
    table, there to catch a variant of your own identity that slipped
    through the matching."""
    if not rows:
        okline("no other identities in this repo: every ident is rewritten")
        return
    t = Table(
        box=box.SIMPLE_HEAD, title=f"{len(rows)} untouched identit"
        f"{'y' if len(rows) == 1 else 'ies'} (kept byte-identical)",
        title_style="bold", border_style="dim",
    )
    t.add_column("ident", style="dim")
    t.add_column("uses", justify="right", style="dim")
    for (nm, em), count in rows[:limit]:
        t.add_row(escape(f"{nm} <{em}>"), str(count))
    if len(rows) > limit:
        t.add_row(f"[dim]… and {len(rows) - limit} more[/]", "")
    console.print(t)
    console.print(
        "[dim]scan this list for missed variants of YOUR identity (an old "
        "employer address, a typo, a broken 'Name <Name>' ident from an hg "
        "import): answer s at the prompt to force-include them for this "
        "repo, or re-run with more --old-email values[/]"
    )


def render_diff(before_lg, after_lg, max_lines, mirror):
    bl, al = before_lg.split("\n"), after_lg.split("\n")
    n = max(len(bl), len(al))
    paired = len(bl) == len(al)
    changed = (
        [ANSI_RE.sub("", x) != ANSI_RE.sub("", y) for x, y in zip(bl, al)]
        if paired
        else [True] * n
    )
    nchanged = sum(changed)
    shown = n if max_lines == 0 else min(n, max_lines)

    t = Table(
        box=box.SIMPLE_HEAVY, expand=True, padding=(0, 1), pad_edge=False,
        title=f"before ⇄ after, all branches + tags, 2 lines per commit · "
              f"{nchanged}/{n} lines differ",
        title_style="bold",
    )
    t.add_column("BEFORE", ratio=1, overflow="fold")
    t.add_column("", width=1)
    t.add_column("AFTER", ratio=1, overflow="fold")
    for i in range(shown):
        b = Text.from_ansi(bl[i]) if i < len(bl) else Text("")
        a = Text.from_ansi(al[i]) if i < len(al) else Text("")
        mark = (
            Text("≠", style="bold yellow")
            if i < len(changed) and changed[i]
            else Text(" ", style="dim")
        )
        t.add_row(b, mark, a)
    console.print(t)
    if shown < n:
        beyond = sum(changed[shown:])
        console.print(
            f"[dim]… {n - shown} more lines not shown ({beyond} of them differ). "
            f"Use --log-lines 0, or inspect the mirror:[/] "
            f"[bold]git -C '{escape(str(mirror))}' lga[/]"
        )
    if not paired:
        console.print(
            "[bold red]note:[/] before/after line counts differ, so the graph "
            "shape changed; expect the sanity checks below to fail"
        )


def render_checks(checks):
    all_ok = all(c.ok for c in checks)
    t = Table(
        box=box.SIMPLE_HEAD, title="sanity checks (after vs before)",
        title_style="bold", border_style="green" if all_ok else "red",
    )
    t.add_column("", width=2)
    t.add_column("check", style="bold")
    t.add_column("result")
    for c in checks:
        mark = (
            Text("✗", style="bold red") if not c.ok
            else Text("⚠", style="yellow") if c.warn
            else Text("✓", style="bold green")
        )
        t.add_row(mark, c.name, escape(c.detail))
    console.print(t)
    if all_ok:
        console.print("[bold green]all checks passed[/]")
    else:
        console.print("[bold red]CHECKS FAILED: this repo will NOT be pushed[/]")
    return all_ok


def intro():
    """Static explanation of the whole pipeline, shown before anything is
    asked or done."""
    body = "\n".join([
        "This tool rewrites the ENTIRE history of the GitHub repos you select.",
        "It never touches a remote without asking you first. What happens to",
        "each repo, step by step:",
        "",
        "  1  mirror-clone into a local work dir (the remote is only read)",
        "  2  drop GitHub's read-only refs/pull/* (cannot and must not be pushed)",
        "  3  snapshot BEFORE: every commit ident, date, tree, parent, ref, tag",
        "  4  scan for matching identities and show EXACTLY what would change",
        "     → [bold]you confirm before the local rewrite[/]; a repo with no",
        "     matches is skipped right there and never pushed",
        "  5  rewrite, commit by commit: matched commits get the new identity",
        "     and a fresh signature; everything else keeps its exact bytes,",
        "     hash and signature (only moved parent links are swapped)",
        "  6  tag surgery: foreign tags restored byte-for-byte, your tags",
        "     re-signed with the tagger date kept",
        "  7  snapshot AFTER, then a side-by-side before ⇄ after log with the",
        "     idents and emails visible → [bold]you confirm it looks correct[/]",
        "  8  sanity checks: 10 invariants proving nothing unintended changed",
        "  9  push mode only, per repo: [bold]you confirm once more[/], then",
        "     force-push, then the remote refs are verified against the mirror",
        "",
        "A repo that fails a single sanity check is never pushed. A dry run",
        "(the default) stops after step 8 and keeps the mirrors for inspection.",
        "",
        "[bold red]permanent side effects once pushed:[/]",
        "  • your rewritten commits and ALL their descendants get new hashes;",
        "    those descendants lose any existing signatures (unavoidable)",
        "  • every existing clone anywhere must be re-cloned",
        "  • refs/pull/* on GitHub keep the old commits alive (old hashes in",
        "    issues/PRs still resolve) until GitHub Support GCs them on request",
        "  • forks keep the old history",
        "",
        "[dim]idempotent: re-running (even after an abort) changes nothing further[/]",
    ])
    console.print(Panel(
        body, title="[bold red]☠ DANGER ZONE: git history rewrite[/]",
        border_style="red",
    ))


def contract(args):
    """The chosen configuration, right before anything runs."""
    mode = (
        "[bold white on red] PUSH MODE [/] rewritten history WILL be force-pushed "
        "for every repo whose checks pass, after a typed confirmation and one "
        "more per-repo confirmation"
        if args.push
        else "[bold black on green] DRY RUN [/] mirrors are rewritten locally and "
             "kept for inspection. NOTHING is pushed"
    )
    lines = [
        mode, "",
        f"[bold]old email(s)[/] (exact, case-sensitive): "
        f"{escape(', '.join(args.old_emails))}",
        f"[bold]new email:[/] {escape(args.new_email)}",
    ]
    if args.old_names:
        lines += [
            f"[bold]old name(s)[/] (case-insensitive 'contains' match): "
            f"{escape(', '.join(args.old_names))}",
            f"[bold]new name[/] (replaces the whole name field on match): "
            f"{escape(args.new_name)}",
        ]
    else:
        lines += ["[dim]name rewriting: off (emails only)[/]"]
    console.print(Panel("\n".join(lines),
                        title="[bold]your configuration[/]",
                        border_style="red" if args.push else "yellow"))


def _pr_cell(m):
    if not m:
        return "?"
    return f"{m.get('prOpen', 0)} open / {m.get('prTotal', 0)}"


def show_plan(selected, meta, args):
    t = Table(
        box=box.SIMPLE_HEAD, title_style="bold",
        title=f"{len(selected)} repo(s) queued, processed oldest-updated first "
              "(preserves GitHub's 'last updated' ordering)",
    )
    t.add_column("#", justify="right")
    t.add_column("repo", style="bold")
    t.add_column("last updated")
    t.add_column("visibility")
    t.add_column("size", justify="right")
    t.add_column("forks", justify="right")
    t.add_column("PRs", justify="right")
    t.add_column("url")
    for i, name in enumerate(selected, 1):
        m = meta.get(name, {})
        vis = "private" if m.get("isPrivate") else ("public" if m else "?")
        if m.get("isArchived"):
            vis += " · archived"
        t.add_row(
            str(i), name,
            (m.get("updatedAt") or "?")[:10],
            vis,
            f"{m.get('diskUsage') or 0} KB" if m else "?",
            str(m.get("forkCount", "?")) if m else "?",
            _pr_cell(m),
            escape(repo_url(args.url_template, name)),
        )
    console.print(t)
    if args.push and any(meta.get(n, {}).get("isArchived") for n in selected):
        console.print(
            "[yellow]note:[/] archived repos are read-only on GitHub; each "
            "one is unarchived just before its force-push and re-archived "
            "right after (unarchiving needs admin permission on the repo)"
        )
    if any(meta.get(n, {}).get("forkCount") or meta.get(n, {}).get("prTotal")
           for n in selected):
        console.print(
            "[yellow]note:[/] forks and PR refs keep the OLD commits alive on "
            "GitHub's side even after a force-push; only GitHub Support can "
            "garbage-collect them"
        )


def final_summary(results, workdir, push_mode, meta):
    t = Table(box=box.SIMPLE_HEAD, title="summary", title_style="bold")
    for col in ("repo", "status", "commits", "rewritten", "re-hashed",
                "kept", "tags re-signed", "forks", "PRs", "mirror"):
        t.add_column(col)
    for r in results:
        s = r.stats
        m = meta.get(r.repo, {})
        style = ("green" if r.ok and "PUSHED" in r.status
                 else "red" if not r.ok
                 else "dim" if "SKIPPED" in r.status or "DECLINED" in r.status
                 else "")
        t.add_row(
            r.repo, Text(r.status, style=style),
            str(s.get("commits", "-")), str(s.get("rewritten", "-")),
            str(s.get("cascaded", "-")), str(s.get("kept", "-")),
            str(s.get("retagged", "-")),
            str(m.get("forkCount", "?")) if m else "?",
            _pr_cell(m),
            escape(r.mirror or "-"),
        )
    console.print(t)
    console.print(f"work dir: [bold]{escape(str(workdir))}[/]")
    pushed = [r.repo for r in results if "PUSHED" in r.status]
    if push_mode and pushed:
        forks = sum(meta.get(n, {}).get("forkCount") or 0 for n in pushed)
        prs = sum(meta.get(n, {}).get("prTotal") or 0 for n in pushed)
        opens = sum(meta.get(n, {}).get("prOpen") or 0 for n in pushed)
        console.print(Panel(
            f"across the pushed repos, {forks} fork(s) and {prs} PR(s) "
            f"({opens} still open) keep referencing the OLD history on "
            "GitHub's side.\n"
            "Old commits also stay fetchable via refs/pull/* and unreachable "
            "objects until GitHub Support garbage-collects them; open a "
            "support request if the old identity must disappear entirely.\n"
            "Re-clone every existing checkout of these repos.",
            title="[bold]after the push[/]", border_style="yellow",
        ))
