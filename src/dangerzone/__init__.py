"""Rewrite your author/committer identity across your GitHub repos, carefully.

Interactive, step-by-step port of dangerzone.sh. For every selected repo (all
branches + tags): rewrite your old email to the new one, optionally replace
author/committer/tagger names that CONTAIN an old name (case-insensitive) with
a new name, sign your commits and annotated tags, and leave other people's
commits maximally untouched:

  * names, dates (raw epoch + tz), messages and trees preserved byte-for-byte
  * foreign commits with no rewritten ancestor keep their exact hash AND
    original signature; descendants of your commits get new hashes and lose
    their signatures (cryptographically unavoidable)
  * annotated tags you created are re-signed with the new identity; foreign
    tags stay byte-identical when their target commit did not move
  * idempotent: re-running changes nothing, so an aborted run is resumable

Run without flags for the fully guided mode: every input is asked
interactively, every pipeline step is narrated, and permission is asked
before each consequential action. Each repo is mirror-cloned into a work dir;
the exact identity rewrites are shown (and confirmed) BEFORE they are
applied; the result is shown as a side-by-side before/after log with idents
and emails visible (and confirmed) before the sanity checks run. Nothing
touches GitHub unless push mode is chosen AND all checks pass AND you confirm
once globally (typed) and once per repo.

NOT undone by this tool, even after pushing: refs/pull/* on GitHub keep the
old commits alive until GitHub Support garbage-collects them on request,
forks keep the old history, and every existing clone must be re-cloned.
"""
