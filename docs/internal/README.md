# What the code cites

Comments in Uro's code point here. You don't need any of it to use Uro; the [guides](../README.md)
are for that.

- **`D-126` in a comment** is a row of [decisions.md](decisions.md): why something is the way it is.
  Read it before changing the line it sits beside.
- **`docs/03` in a comment** is the file whose name starts with `03`, here or among the guides.
- `B3`, `P2` and the like after `docs/18` are rows of [18-gap-findings.md](18-gap-findings.md).

**A new decision** goes at the bottom of decisions.md with the next number (fetch `main` first: other
work takes numbers too). A past one is never edited; a reversal is a new row naming the old. The log
holds the decisions that code or a doc here cites, so numbers are missing where nothing cites one.

`packages/uro-core/tests/test_docs.py` fails when a citation or a link points at nothing. Plans, open
questions and other working notes don't belong in the repo: `docs/notes/` is ignored by git.
