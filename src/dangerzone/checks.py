"""Identity matching, the per-repo rewrite plan, and the sanity checks that
pair the before/after commit graphs and verify the rewrite did exactly what
it promises: nothing more, nothing less. This module contains all matching
semantics; the shell commit filter only ever compares exact strings that were
computed here."""

from dataclasses import dataclass
from functools import cached_property

from .gitops import GOOD_SIG, commit_has_sig, tag_has_sig, tag_message


@dataclass(frozen=True)
class RewriteSpec:
    """What to rewrite. Emails match case-insensitively (the same mailbox in
    practice); the replacement is written exactly as given. Names match when
    they CONTAIN one of old_names (case-insensitive) AND the ident's email is
    one of ours (an old email or the new one); the whole name field is then
    replaced by new_name. A matching name on someone else's ident is never
    touched."""
    old_emails: tuple
    new_email: str
    old_names: tuple = ()
    new_name: str = ""

    @cached_property
    def _old_lower(self):
        return frozenset(e.lower() for e in self.old_emails)

    def is_old(self, email):
        return email.lower() in self._old_lower

    def is_mine(self, email):
        low = email.lower()
        return low in self._old_lower or low == self.new_email.lower()


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    warn: bool = False  # passed, but with a caveat


# ---------------------------------------------------------------------------
# identity matching


def name_matched(name, old_names):
    low = name.lower()
    return any(p.lower() in low for p in old_names)


def _mailbox_key(email):
    """Collapse an email to the mailbox it plausibly delivers to: lowercase,
    +tag stripped, dots in the local part ignored, googlemail == gmail.
    Deliberately liberal (dots only truly fold on gmail): it powers a
    SUGGESTION the user confirms per repo, never an automatic match."""
    local, _, domain = email.lower().rpartition("@")
    local = local.split("+", 1)[0].replace(".", "")
    if domain == "googlemail.com":
        domain = "gmail.com"
    return f"{local}@{domain}"


def similar_emails(before, spec):
    """Emails in the repo that are NOT matched by the spec but look like
    they could be the same mailbox as an old email. Returns sorted
    (email, ident count) pairs."""
    targets = {_mailbox_key(e) for e in spec.old_emails}
    seen = {}
    for c in before.commits.values():
        for em in (c.ae, c.ce):
            seen[em] = seen.get(em, 0) + 1
    for t in before.tags.values():
        if t.objtype == "tag":
            em = t.tagger_email.strip("<>")
            seen[em] = seen.get(em, 0) + 1
    return sorted(
        (em, n) for em, n in seen.items()
        if _mailbox_key(em) in targets
        and not spec.is_old(em)
        and em.lower() != spec.new_email.lower()
    )


def untouched_idents(before, spec, matched):
    """Every distinct (name, email) ident the rewrite will NOT touch, with
    its occurrence count. Shown alongside the plan so a missed variant of
    your own identity is easy to spot."""
    seen = {}

    def note(nm, em):
        if not (spec.is_old(em) or (nm, em) in matched):
            seen[(nm, em)] = seen.get((nm, em), 0) + 1

    for c in before.commits.values():
        note(c.an, c.ae)
        note(c.cn, c.ce)
    for t in before.tags.values():
        if t.objtype == "tag":
            note(t.tagger_name, t.tagger_email.strip("<>"))
    return sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))


def matched_ident_set(before, spec):
    """Every distinct (name, email) author/committer/tagger ident in the repo
    whose name the substring scan catches AND whose email is one of ours.
    Someone else's commit with a matching name is left alone."""
    if not spec.old_names:
        return set()
    idents = set()
    for c in before.commits.values():
        for nm, em in ((c.an, c.ae), (c.cn, c.ce)):
            if spec.is_mine(em) and name_matched(nm, spec.old_names):
                idents.add((nm, em))
    for t in before.tags.values():
        if t.objtype != "tag":
            continue
        em = t.tagger_email.strip("<>")
        if spec.is_mine(em) and name_matched(t.tagger_name, spec.old_names):
            idents.add((t.tagger_name, em))
    return idents


def planned_rewrites(before, spec, matched):
    """Exactly which identities would change, and how often. Shown to the
    user (and confirmed) BEFORE the rewrite touches the mirror."""
    plan = {}

    def note(role, nm, em):
        nn = spec.new_name if (nm, em) in matched else nm
        ne = spec.new_email if spec.is_old(em) else em
        if (nn, ne) != (nm, em):
            entry = plan.setdefault(
                (f"{nm} <{em}>", f"{nn} <{ne}>"), {"roles": set(), "count": 0}
            )
            entry["roles"].add(role)
            entry["count"] += 1

    for c in before.commits.values():
        note("author", c.an, c.ae)
        note("committer", c.cn, c.ce)
    for t in before.tags.values():
        if t.objtype == "tag":
            note("tagger", t.tagger_name, t.tagger_email.strip("<>"))
    return plan


# ---------------------------------------------------------------------------
# graph pairing


def pair_graphs(before, after):
    """Walk both graphs in lockstep from the paired ref tips: parents pair
    positionally (parent order is preserved by the rewrite). Gives an exact
    old-commit to new-commit bijection without relying on log ordering."""
    mapping, errors, stack = {}, [], []
    for name, bsha in before.heads.items():
        asha = after.heads.get(name)
        if asha:
            stack.append((bsha, asha))
    for name, bt in before.tags.items():
        at = after.tags.get(name)
        if not at:
            continue
        btgt, atgt = bt.peeled or bt.sha, at.peeled or at.sha
        if btgt in before.commits and atgt in after.commits:
            stack.append((btgt, atgt))
    while stack:
        b, a = stack.pop()
        prev = mapping.get(b)
        if prev is not None:
            if prev != a:
                errors.append(f"{b[:12]} maps to both {prev[:12]} and {a[:12]}")
            continue
        mapping[b] = a
        bc, ac = before.commits.get(b), after.commits.get(a)
        if bc is None or ac is None:
            errors.append(f"unknown commit while pairing: {b[:12]} / {a[:12]}")
            continue
        if len(bc.parents) != len(ac.parents):
            errors.append(
                f"{b[:12]}: parent count {len(bc.parents)} -> {len(ac.parents)}"
            )
            continue
        stack.extend(zip(bc.parents, ac.parents))
    return mapping, errors


# ---------------------------------------------------------------------------
# the check battery


def analyze(mirror, before, after, spec, matched, verify_ok):
    checks = []

    def add(name, ok, detail, warn=False):
        checks.append(Check(name, ok, detail, warn))

    # 1. ref inventory
    hb, ha, tb, ta = (
        set(before.heads), set(after.heads), set(before.tags), set(after.tags)
    )
    refs_ok = hb == ha and tb == ta
    add(
        "ref inventory unchanged",
        refs_ok,
        f"{len(ha)} branches, {len(ta)} tags"
        if refs_ok
        else f"branch diff: {sorted(hb ^ ha)}, tag diff: {sorted(tb ^ ta)}",
    )

    # 2. graph bijection
    mapping, errors = pair_graphs(before, after)
    bij = (
        not errors
        and set(mapping) == set(before.commits)
        and set(mapping.values()) == set(after.commits)
        and len(set(mapping.values())) == len(mapping)
    )
    add(
        "history graph 1:1 (same shape, same parent order)",
        bij,
        f"{len(mapping)} commits paired"
        if bij
        else "; ".join(errors[:3]) or "unreachable or extra commits after rewrite",
    )

    pairs = [
        (before.commits[b], after.commits[a])
        for b, a in mapping.items()
        if b in before.commits and a in after.commits
    ]

    # 3-5. per-commit preservation (idents are handled by check 7)
    for label, differs in [
        ("file contents (trees) byte-identical",
         lambda b, a: b.tree != a.tree),
        ("author/committer dates preserved (epoch+tz)",
         lambda b, a: b.ad != a.ad or b.cd != a.cd),
        ("commit messages preserved",
         lambda b, a: b.body != a.body),
    ]:
        bad = [(b, a) for b, a in pairs if differs(b, a)]
        add(
            label,
            not bad,
            f"all {len(pairs)} commits"
            if not bad
            else f"{len(bad)} differ, e.g. {bad[0][0].sha[:12]} -> {bad[0][1].sha[:12]}",
        )

    # 6. old identity purged (emails exact; names by the same substring scan,
    #    but only on idents carrying one of OUR emails — a matching name on
    #    someone else's ident stays by design)
    left_c = [
        c.sha for c in after.commits.values()
        if spec.is_old(c.ae) or spec.is_old(c.ce)
        or (spec.is_mine(c.ae) and name_matched(c.an, spec.old_names))
        or (spec.is_mine(c.ce) and name_matched(c.cn, spec.old_names))
    ]
    left_t = [
        t.name for t in after.tags.values()
        if spec.is_old(t.tagger_email.strip("<>"))
        or (t.objtype == "tag"
            and spec.is_mine(t.tagger_email.strip("<>"))
            and name_matched(t.tagger_name, spec.old_names))
    ]
    add(
        "old identity fully purged (emails + names, commits + taggers)",
        not left_c and not left_t,
        "0 occurrences left"
        if not (left_c or left_t)
        else f"{len(left_c)} commits, {len(left_t)} tags still carry it",
    )

    # 7. every ident change intended, every hash change justified
    def expected(b):
        return (
            spec.new_name if (b.an, b.ae) in matched else b.an,
            spec.new_email if spec.is_old(b.ae) else b.ae,
            spec.new_name if (b.cn, b.ce) in matched else b.cn,
            spec.new_email if spec.is_old(b.ce) else b.ce,
        )

    rewritten, cascaded, kept, wrong = [], [], [], []
    for b, a in pairs:
        exp = expected(b)
        cur = (a.an, a.ae, a.cn, a.ce)
        was = (b.an, b.ae, b.cn, b.ce)
        parent_moved = any(mapping.get(p, p) != p for p in b.parents)
        if cur != exp:
            wrong.append(
                f"{b.sha[:12]}: ident is {cur[0]} <{cur[1]}> / {cur[2]} <{cur[3]}>, "
                f"expected {exp[0]} <{exp[1]}> / {exp[2]} <{exp[3]}>"
            )
        elif exp != was:  # this commit was meant to be rewritten
            if a.sha == b.sha:
                wrong.append(f"{b.sha[:12]}: matched but object unchanged")
            else:
                rewritten.append((b, a))
        elif parent_moved:
            cascaded.append((b, a))
        elif a.sha != b.sha:
            wrong.append(
                f"{b.sha[:12]}: hash changed with no cause "
                "(no match, no moved parent)"
            )
        else:
            kept.append((b, a))
    add(
        "idents rewritten exactly & minimally (foreign history untouched)",
        not wrong,
        f"{len(rewritten)} rewritten, {len(cascaded)} re-hashed (descendants of "
        f"rewritten), {len(kept)} byte-identical incl. original signatures"
        if not wrong
        else "; ".join(wrong[:3]),
    )

    # 8. rewritten commits are signed
    if not rewritten:
        add("rewritten commits signed", True,
            "nothing matched the old identity in this repo (already clean)")
    elif verify_ok:
        bad_sig = [a.sha for b, a in rewritten if a.sig not in GOOD_SIG]
        add(
            "rewritten commits signed & signature valid",
            not bad_sig,
            f"{len(rewritten)}/{len(rewritten)} valid"
            if not bad_sig
            else f"{len(bad_sig)} invalid/missing, e.g. {bad_sig[0][:12]}",
        )
    else:
        bad_sig = [a.sha for b, a in rewritten if not commit_has_sig(mirror, a.sha)]
        add(
            "rewritten commits signed (presence only, verification unavailable)",
            not bad_sig,
            f"{len(rewritten)}/{len(rewritten)} carry a signature"
            if not bad_sig
            else f"{len(bad_sig)} unsigned, e.g. {bad_sig[0][:12]}",
            warn=True,
        )

    # 9. tags
    tag_probs, mine, identical, retargeted = [], 0, 0, 0
    for name, bt in before.tags.items():
        at = after.tags.get(name)
        if at is None:
            tag_probs.append(f"{name}: missing after rewrite")
            continue
        btgt, atgt = bt.peeled or bt.sha, at.peeled or at.sha
        want = mapping.get(btgt, btgt)
        if atgt != want:
            tag_probs.append(f"{name}: targets {atgt[:12]}, expected {want[:12]}")
            continue
        if bt.objtype == "tag":
            t_email = bt.tagger_email.strip("<>")
            email_hit = spec.is_old(t_email)
            name_hit = (bt.tagger_name, t_email) in matched
            if email_hit or name_hit:
                mine += 1
                exp_name = spec.new_name if name_hit else bt.tagger_name
                exp_email = spec.new_email if email_hit else t_email
                if (at.tagger_name, at.tagger_email.strip("<>")) != (exp_name, exp_email):
                    tag_probs.append(f"{name}: tagger ident not rewritten as planned")
                elif at.tagger_date != bt.tagger_date:
                    tag_probs.append(f"{name}: tagger date changed")
                elif not tag_has_sig(mirror, at.sha):
                    tag_probs.append(f"{name}: re-created but not signed")
                elif (tag_message(mirror, at.sha).rstrip(b"\n")
                      != tag_message(mirror, bt.sha).rstrip(b"\n")):
                    tag_probs.append(f"{name}: tag message changed")
            elif want == btgt:
                if at.sha != bt.sha:
                    tag_probs.append(
                        f"{name}: foreign tag rewritten although target unmoved"
                    )
                else:
                    identical += 1
            else:
                retargeted += 1
        elif want != btgt:
            retargeted += 1
        else:
            identical += 1
    add(
        "tags consistent (targets mapped, mine re-signed, foreign kept)",
        not tag_probs,
        f"{mine} of mine re-signed, {identical} byte-identical, {retargeted} retargeted"
        if not tag_probs
        else "; ".join(tag_probs[:3]),
    )

    # 10. no stray refs
    add(
        "no leftover refs (refs/original, refs/pull)",
        not after.others,
        "clean" if not after.others else ", ".join(after.others[:5]),
    )

    stats = {
        "commits": len(before.commits),
        "rewritten": len(rewritten),
        "cascaded": len(cascaded),
        "kept": len(kept),
        "branches": len(after.heads),
        "tags": len(after.tags),
        "retagged": mine,
    }
    return checks, stats
