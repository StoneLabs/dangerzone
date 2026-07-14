# Welcome to the dangerzone, let's change some histories!

Rewrite your author/committer identity across your GitHub repos: **all
branches and tags**, signed, fully interactive, with side-by-side
before/after logs and dozens of sanity checks before anything is pushed.

WARNING: THIS SCRIPT PERFORMS EXTREMELY DANGEROUS GIT OPERATIONS.
IF YOU DO NOT UNDERSTAND THE IMPLICATIONS, DO NOT USE IT. I TRIED
HARD TO MAKE IT AS SAFE AS POSSIBLE, BUT THERE ARE NO GARANTEES 
NOTHING GOES WRONG!

## Running it

```sh
uv run dangerzone          # fully guided. Nothing is ever pushed without explicit confirmation
```

Flags pre-answer the corresponding questions (`--help` lists them all):

## What it rewrites

- **Emails**: case-insensitive match. The replacement email is written
  exactly as you give it.
- **Names** (optional): an author/committer/tagger name that **contains**
  an old name (case-insensitive) has its whole name field replaced by the
  new name — but **only on idents carrying one of your emails** (an old one
  or the new one). Someone else's commit with a matching name is never
  touched. Every repo shows a **"planned identity rewrites" table first and
  asks you to confirm it** before the local rewrite runs.

Rewritten commits and your annotated tags are re-signed as the new identity.
Unmatched names/emails, all dates (raw epoch + timezone), messages and file
trees are preserved byte-for-byte. Foreign commits with no rewritten ancestor
keep their **exact hash and original signature**; foreign commits whose
parents moved are re-created byte-identical apart from the parent links.

## Sanity checks

A repo that fails a single sanity check is never pushed. Failures stop the
run (or ask whether to continue). `--yes` skips the per-repo confirmations
for unattended use.

- ref inventory unchanged (same branch and tag names)
- history graph 1:1, same shape and parent order (exact commit bijection via
  lockstep graph walk)
- file contents (trees) byte-identical for every commit
- dates (epoch + tz) and messages preserved
- old identity fully purged: emails exactly, names via the same substring
  scan on your own idents, in commits and tag taggers
- idents rewritten exactly & minimally => no unecessary hash changes
- every rewritten commit carries a valid signature (degrades to
  presence-only if local signature verification is not set up)
- tags: targets mapped correctly, yours re-signed with tagger date and
  message kept, foreign tags byte-identical where possible
- no leftover `refs/original` / `refs/pull`

## What this can NOT undo (even after pushing)

- `refs/pull/*` on GitHub keep the old commits alive: old hashes in
  issues/PRs still resolve until **GitHub Support** garbage-collects the
  repos on request
- forks retain the old history
- every existing clone anywhere must be re-cloned
- descendants of rewritten commits get new hashes and lose any existing
  signatures (cryptographically unavoidable)
