"""Git plumbing: subprocess helpers, repo snapshots, and the history rewrite
itself. The rewrite is plain Python walking the commit graph oldest-first;
no filter-branch, no embedded shell. This module knows nothing about the CLI,
it only talks to git."""

import re
import subprocess
import tempfile
from collections import deque
from dataclasses import dataclass

from rich.markup import escape

# Derived from the user's `git lg` alias, with the identities (including the
# EMAILS) moved to a second line per commit, so ident changes are fully
# visible in the before/after diff. Line 1: hash, decorations, subject,
# relative date, signature status:key. Line 2: author ident, plus the
# committer ident when it differs. The \x1f markers let _collapse_idents()
# compare the two idents; they never reach the screen.
DIFF_PRETTY = (
    "%Cred%h%Creset -%C(magenta)%d%Creset %s "
    "%Cgreen(%cr)%Creset %C(yellow)%G?:%<(10,ltrunc)%GK%Creset"
    "%n%x1f%C(bold blue)%an <%ae>%Creset%x1f%C(cyan) · %cn <%ce>%Creset%x1f"
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _collapse_idents(lg):
    """Drop the committer from an ident line when it equals the author."""
    out = []
    for line in lg.split("\n"):
        if "\x1f" not in line:
            out.append(line)
            continue
        parts = line.split("\x1f")
        if len(parts) != 4:  # unexpected shape: just strip the markers
            out.append(line.replace("\x1f", ""))
            continue
        prefix, author, committer, rest = parts
        if _ANSI_RE.sub("", committer) == " · " + _ANSI_RE.sub("", author):
            out.append(prefix + author + rest)
        else:
            out.append(prefix + author + committer + rest)
    return "\n".join(out)

FS = "\x1f"  # field separator for structured log parsing
LOG_FORMAT = FS.join(
    ["%H", "%T", "%P", "%an", "%ae", "%ad", "%cn", "%ce", "%cd", "%G?", "%B"]
)
GOOD_SIG = {"G", "U"}  # valid signature (U = valid but untrusted key)


class GitError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# subprocess helpers


def git(cwd, *args, env=None, check=True, binary=False, stdin_data=None):
    r = subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=stdin_data, capture_output=True
    )
    if check and r.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed (exit {r.returncode}):\n"
            f"{r.stderr.decode('utf-8', 'replace').strip()}"
        )
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def git_config_global(key):
    r = subprocess.run(
        ["git", "config", "--global", key], capture_output=True, text=True
    )
    return r.stdout.strip() if r.returncode == 0 else None


def run_stream(cmd, cwd, env, status=None, label=""):
    """Run a command, streaming its last output line into a rich status.
    Raises GitError with the collected output tail on failure."""
    p = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    tail = deque(maxlen=40)
    buf = b""
    while True:
        chunk = p.stdout.read(4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()  # possibly incomplete line
        for t in parts:
            s = t.decode("utf-8", "replace").strip()
            if s:
                tail.append(s)
                if status:
                    status.update(f"[bold]{escape(label)}[/] · {escape(s[:120])}")
    if buf.strip():
        tail.append(buf.decode("utf-8", "replace").strip())
    p.wait()
    if p.returncode != 0:
        raise GitError(
            f"{' '.join(map(str, cmd))} failed (exit {p.returncode}):\n"
            + "\n".join(tail)
        )


# ---------------------------------------------------------------------------
# repo snapshots (structured state used for the checks + the diff view)


@dataclass
class CommitInfo:
    sha: str
    tree: str
    parents: list
    an: str
    ae: str
    ad: str  # raw: "epoch tz"
    cn: str
    ce: str
    cd: str
    sig: str  # %G?
    body: str


@dataclass
class TagInfo:
    name: str
    sha: str
    objtype: str  # "tag" (annotated) or "commit" (lightweight)
    peeled: str  # target commit for annotated tags, "" for lightweight
    tagger_name: str = ""
    tagger_email: str = ""  # includes <>, as for-each-ref prints it
    tagger_date: str = ""


@dataclass
class Snapshot:
    heads: dict
    tags: dict
    commits: dict
    others: list  # refs outside refs/heads + refs/tags (should be empty)
    lg: str  # the colored two-line-per-commit graph view for the diff


def snapshot(repo):
    heads = {}
    for line in git(
        repo, "for-each-ref", "refs/heads",
        "--format=%(refname:strip=2)%00%(objectname)",
    ).splitlines():
        n, s = line.split("\x00")
        heads[n] = s

    tags = {}
    fmt = (
        "%(refname:strip=2)%00%(objectname)%00%(objecttype)%00%(*objectname)"
        "%00%(taggername)%00%(taggeremail)%00%(taggerdate:raw)"
    )
    for line in git(repo, "for-each-ref", "refs/tags", f"--format={fmt}").splitlines():
        f = line.split("\x00")
        tags[f[0]] = TagInfo(f[0], f[1], f[2], f[3], f[4], f[5], f[6])

    others = [
        ref
        for ref in git(repo, "for-each-ref", "--format=%(refname)").splitlines()
        if not ref.startswith(("refs/heads/", "refs/tags/"))
    ]

    commits = {}
    raw = git(
        repo, "log", "-z", "--branches", "--tags", "--date=raw",
        f"--format={LOG_FORMAT}", binary=True,
    ).decode("utf-8", "replace")
    for rec in raw.split("\x00"):
        if not rec.strip():
            continue
        try:
            H, T, P, an, ae, ad, cn, ce, cd, sig, body = rec.split(FS, 10)
        except ValueError as e:
            raise GitError(f"unparseable log record in {repo}: {rec[:120]!r}") from e
        commits[H] = CommitInfo(H, T, P.split(), an, ae, ad, cn, ce, cd, sig, body)

    lg = _collapse_idents(git(
        repo, "log", "--color=always", "--graph", f"--pretty=format:{DIFF_PRETTY}",
        "--abbrev-commit", "--branches", "--tags", "--",
    ))
    return Snapshot(heads, tags, commits, others, lg)


# ---------------------------------------------------------------------------
# raw object access


def commit_message(repo, sha):
    """A commit's message, raw bytes, exactly as stored."""
    raw = git(repo, "cat-file", "commit", sha, binary=True)
    return raw.split(b"\n\n", 1)[1]


def commit_has_sig(repo, sha):
    raw = git(repo, "cat-file", "commit", sha, binary=True)
    headers = raw.split(b"\n\n", 1)[0]
    return any(line.startswith(b"gpgsig") for line in headers.split(b"\n"))


def tag_has_sig(repo, sha):
    return b"SIGNATURE-----" in git(repo, "cat-file", "tag", sha, binary=True)


def tag_message(repo, sha):
    """A tag's message with any trailing signature block removed."""
    raw = git(repo, "cat-file", "tag", sha, binary=True)
    _, _, message = raw.partition(b"\n\n")
    return strip_sig_block(message)


def strip_sig_block(message: bytes) -> bytes:
    """Drop a trailing PGP/SSH signature block from a tag message."""
    out, skipping = [], False
    for line in message.split(b"\n"):
        if re.match(rb"^-----BEGIN (PGP|SSH) SIGNATURE-----$", line):
            skipping = True
        if not skipping:
            out.append(line)
        if re.match(rb"^-----END (PGP|SSH) SIGNATURE-----$", line):
            skipping = False
    return b"\n".join(out)


# ---------------------------------------------------------------------------
# the rewrite: plain Python, commit by commit, oldest first


def topo_order(commits):
    """Commit shas ordered so that every parent comes before its children."""
    indegree = {sha: 0 for sha in commits}
    children = {sha: [] for sha in commits}
    for sha, c in commits.items():
        for p in c.parents:
            if p in commits:
                children[p].append(sha)
                indegree[sha] += 1
    queue = deque(sorted(sha for sha, d in indegree.items() if d == 0))
    order = []
    while queue:
        sha = queue.popleft()
        order.append(sha)
        for child in children[sha]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if len(order) != len(commits):
        raise GitError("commit graph has a cycle or missing parents")
    return order


def rewrite_history(repo, before, spec, matched, base_env, progress=None):
    """Rebuild the history with the new identities. Returns the complete
    {old sha: new sha} mapping (identity for untouched commits).

    Walks the graph oldest-first. Three explicit cases per commit:
      * its ident matches:   re-created via `git commit-tree -S`, so it gets
                             the new ident and a fresh signature
      * only a parent moved: raw commit bytes are patched (parent lines
                             swapped, stale signature dropped), everything
                             else stays byte-identical
      * untouched:           the original object is reused, keeping its hash
                             and signature
    """
    mapping = {}
    order = topo_order(before.commits)
    for i, sha in enumerate(order):
        c = before.commits[sha]
        new_parents = [mapping[p] for p in c.parents]
        new_an = spec.new_name if (c.an, c.ae) in matched else c.an
        new_ae = spec.new_email if spec.is_old(c.ae) else c.ae
        new_cn = spec.new_name if (c.cn, c.ce) in matched else c.cn
        new_ce = spec.new_email if spec.is_old(c.ce) else c.ce
        ident_hit = (new_an, new_ae, new_cn, new_ce) != (c.an, c.ae, c.cn, c.ce)

        if ident_hit:
            mapping[sha] = _commit_signed(
                repo, c, new_parents, new_an, new_ae, new_cn, new_ce, base_env
            )
        elif new_parents != c.parents:
            mapping[sha] = _commit_reparented(repo, sha, new_parents)
        else:
            mapping[sha] = sha
        if progress:
            progress(i + 1, len(order))
    return mapping


def _commit_signed(repo, c, parents, an, ae, cn, ce, base_env):
    """Re-create one commit with a new ident and sign it. Dates are passed
    through raw ("epoch tz"), the message as raw bytes."""
    env = dict(
        base_env,
        GIT_AUTHOR_NAME=an, GIT_AUTHOR_EMAIL=ae, GIT_AUTHOR_DATE=c.ad,
        GIT_COMMITTER_NAME=cn, GIT_COMMITTER_EMAIL=ce, GIT_COMMITTER_DATE=c.cd,
    )
    args = ["commit-tree", "-S"]
    for p in parents:
        args += ["-p", p]
    args.append(c.tree)
    return git(repo, *args, env=env,
               stdin_data=commit_message(repo, c.sha)).strip()


def _commit_reparented(repo, sha, new_parents):
    """Re-create one foreign commit whose parents moved: swap only the parent
    lines and drop the now-invalid signature. Idents, dates, message and any
    extra headers stay byte-identical."""
    raw = git(repo, "cat-file", "commit", sha, binary=True)
    header, sep, message = raw.partition(b"\n\n")
    out, in_sig, pi = [], False, 0
    for line in header.split(b"\n"):
        if in_sig and line.startswith(b" "):  # signature continuation line
            continue
        in_sig = False
        if line.startswith(b"parent "):
            out.append(b"parent " + new_parents[pi].encode("ascii"))
            pi += 1
        elif line.startswith((b"gpgsig ", b"gpgsig-sha256 ")):
            in_sig = True
        else:
            out.append(line)
    if pi != len(new_parents):
        raise GitError(f"commit {sha[:12]}: expected {len(new_parents)} parent "
                       f"lines, found {pi}")
    return git(repo, "hash-object", "-t", "commit", "-w", "--stdin",
               stdin_data=b"\n".join(out) + sep + message).strip()


def update_refs(repo, before, mapping):
    """Point every branch and lightweight tag at its rewritten commit, with
    compare-and-swap on the old value. Returns the number of moved refs."""
    lines = []
    for name, tip in before.heads.items():
        new = mapping.get(tip, tip)
        if new != tip:
            lines.append(f"update refs/heads/{name} {new} {tip}")
    for name, t in before.tags.items():
        if t.objtype != "tag":
            new = mapping.get(t.sha, t.sha)
            if new != t.sha:
                lines.append(f"update refs/tags/{name} {new} {t.sha}")
    if lines:
        git(repo, "update-ref", "--stdin",
            stdin_data=("\n".join(lines) + "\n").encode())
    return len(lines)


def rewrite_tags(repo, before, spec, matched, mapping, base_env):
    """Handle annotated tags. Returns (retargeted foreign tags, re-signed own
    tags). Foreign tags whose target did not move are not touched at all."""
    retargeted, resigned = [], []
    for name, t in before.tags.items():
        if t.objtype != "tag":
            continue
        raw = git(repo, "cat-file", "tag", t.sha, binary=True)
        header, sep, message = raw.partition(b"\n\n")
        object_line = next(
            (line for line in header.split(b"\n")
             if line.startswith(b"object ")), b""
        )
        target = object_line[len(b"object "):].decode("ascii", "replace")
        new_target = mapping.get(target, target)

        t_email = t.tagger_email.strip("<>")
        mine = spec.is_old(t_email) or (t.tagger_name, t_email) in matched

        if mine:
            if target not in before.commits:
                raise GitError(f"tag {name}: nested or non-commit tags I "
                               "created are not supported")
            resigned.append(name)
            _tag_signed(repo, t, name, new_target, spec, matched, base_env)
        elif new_target != target:
            if target not in before.commits:
                raise GitError(f"tag {name}: target {target[:12]} moved but is "
                               "not a commit; nested tags are not supported")
            retargeted.append(name)
            _tag_retargeted(repo, t, name, header, sep, message, new_target)
        # else: foreign tag, target unmoved: leave the object alone entirely
    return retargeted, resigned


def _tag_signed(repo, t, name, target, spec, matched, base_env):
    """Re-create one of my annotated tags: new ident where matched, tagger
    date kept, message verbatim, signed."""
    t_email = t.tagger_email.strip("<>")
    env = dict(
        base_env,
        GIT_COMMITTER_NAME=(spec.new_name
                            if (t.tagger_name, t_email) in matched
                            else t.tagger_name),
        GIT_COMMITTER_EMAIL=(spec.new_email if spec.is_old(t_email)
                             else t_email),
        GIT_COMMITTER_DATE=t.tagger_date,
    )
    msg = tag_message(repo, t.sha)
    # git appends the signature block verbatim: without a trailing newline
    # (hg-git tags, hand-crafted tags) the -----BEGIN ...----- marker would
    # be GLUED onto the message's last line, making the signature
    # undetectable and unverifiable. Completing the line is within the
    # message-preservation tolerance (the checks compare rstrip'ed)
    if msg and not msg.endswith(b"\n"):
        msg += b"\n"
    with tempfile.NamedTemporaryFile(suffix=".dz-tagmsg") as f:
        f.write(msg)
        f.flush()
        # --cleanup=verbatim: -F must not strip '#' lines or whitespace
        r = subprocess.run(
            ["git", "tag", "-s", "--cleanup=verbatim", "-F", f.name,
             "-f", name, target],
            cwd=repo, env=env, capture_output=True, stdin=subprocess.DEVNULL,
        )
    if r.returncode != 0:
        raise GitError(
            f"re-signing tag {name} failed:\n"
            f"{r.stderr.decode('utf-8', 'replace')}"
        )


def _tag_retargeted(repo, t, name, header, sep, message, new_target):
    """Re-create one foreign annotated tag whose target commit moved: swap
    only the object line, drop the now-invalid signature, keep everything
    else byte-identical."""
    out = []
    for line in header.split(b"\n"):
        if line.startswith(b"object "):
            out.append(b"object " + new_target.encode("ascii"))
        else:
            out.append(line)
    new_raw = b"\n".join(out) + sep + strip_sig_block(message)
    new_sha = git(repo, "hash-object", "-t", "tag", "-w", "--stdin",
                  stdin_data=new_raw).strip()
    git(repo, "update-ref", f"refs/tags/{name}", new_sha, t.sha)


def delete_refs(repo, prefix):
    dels = git(repo, "for-each-ref", prefix, "--format=delete %(refname)")
    lines = [line for line in dels.splitlines() if line.strip()]
    if lines:
        git(repo, "update-ref", "--stdin", stdin_data=dels.encode())
    return len(lines)


def verify_remote(dst, url, after):
    """Compare the remote's refs against the rewritten mirror after a push."""
    out = git(dst, "ls-remote", url)
    remote = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        remote[ref] = sha
    bad = []
    for n, s in after.heads.items():
        got = remote.get(f"refs/heads/{n}")
        if got != s:
            bad.append(f"branch {n}: remote {str(got)[:12]} != local {s[:12]}")
    for n, t in after.tags.items():
        got = remote.get(f"refs/tags/{n}")
        if got != t.sha:
            bad.append(f"tag {n}: remote {str(got)[:12]} != local {t.sha[:12]}")
    for ref in remote:
        if ref.endswith("^{}") or ref == "HEAD" or ref.startswith("refs/pull/"):
            continue
        if ref.startswith("refs/heads/") and ref[len("refs/heads/"):] not in after.heads:
            bad.append(f"remote-only branch appeared: {ref}")
        if ref.startswith("refs/tags/") and ref[len("refs/tags/"):] not in after.tags:
            bad.append(f"remote-only tag appeared: {ref}")
    return bad
