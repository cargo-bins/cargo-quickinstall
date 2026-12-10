# Code review

## Quality bar

Review (and write) changes for, in order:

1. Correctness, including failure paths: does the chain keep going, does a
   failure get recorded, can two runs race?
2. Security: build jobs run untrusted crate code. No secrets or write tokens
   reach them, nothing they produce is trusted later, actions pinned by SHA.
3. Simplicity: the smallest change that solves the problem; touch as few
   places as possible; no new knobs without a concrete need.
4. Maintainability and readability: comments explain why; nothing that needs
   updating by hand later (target lists, per-crate special cases).
5. Consistency with the surrounding workflows and scripts.
6. Cost: GitHub API requests (shared 1000/hour `GITHUB_TOKEN` limit), runners
   (concurrent jobs shared across the org, macOS especially), build throughput. Measure from run
   history when a claim matters.

## Tone

Short and in the maintainer's own style:

- Review body: `Thank you!` or `Thank you! LGTM, just some nits`.
- Inline comments: one short sentence, e.g. `Nit: ...`, `Maybe ...?`,
  `We should ...`, `Why not ...?`, `Drop this`.
- Prefer ```` ```suggestion ```` blocks for concrete changes.
- No checklists of what was checked, no trade-off essays.

## On GitHub

- Post a review as one `COMMENT` review with inline comments, not many single comments.
- On PRs you opened, reply to review comments directly on GitHub.
- Reviews of other people's PRs: show the draft to the maintainer before
  posting. Approving is the maintainer's call.
