---
name: gh-token
description: Get a repo-scoped GitHub App token (valid 1 h) from the VM state DB. Use when git push or gh calls fail with 401 (expired token).
---

GitHub access uses **repo-scoped GitHub App tokens** (valid 1 h, scoped to ONE
repo at mint time). They live in the VM state DB (`/data/state/state.db`,
table `tokens`, one row per repo) — there is no global `gh_token` file any
more, and nothing is written under `/data/state` as a loose file.

`vm-tools token <owner/repo>` returns the stored token while it is still valid
and otherwise mints and stores a fresh one:

```bash
export GITHUB_TOKEN="$(vm-tools token <owner/repo>)"
```

To force a brand-new token regardless of the stored one (e.g. it was revoked):

```bash
vm-tools mint-gh-token <owner/repo>     # prints a fresh 1 h token for that repo
```

git inside `/root/work/<repo>` uses a credential helper that reads
`$GITHUB_TOKEN` from the environment, and the `gh` CLI honours the same
variable — export it in every shell that needs it.

Notes:

- `vm-tools start-work` mints and stores the token for its repo itself and
  tells the worker to `export GITHUB_TOKEN` from it; refresh it with this skill
  on a 401 (the worker's wrapped prompt carries the same rule).
- The token is scoped to the repository you name: use the `owner/repo` of the
  repo you are working on, not another one.
