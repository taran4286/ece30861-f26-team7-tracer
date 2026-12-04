# .github/: CI and repo settings

| File | Does |
| --- | --- |
| `CODEOWNERS` | Makes all four team members owners of everything; the PR stats issue lists these owners |
| `workflows/gitleaks.yml` | Scans the full git history for secrets on every PR and push to `main`; must stay at 0 findings |
| `workflows/pr-stats.yml` and `scripts/pr-stats.js` | Rebuild the pinned "PR stats" issue on PR open/close/reopen/branch updates, submitted/dismissed reviews, pushes to main, or a manual run. The issue is the open one whose body starts with `<!-- pr-stats -->`; if none is open, the script creates one and pins it, only warning if the pin fails. The table lists `@user` owners from `CODEOWNERS` (case-insensitive, team owners skipped): authored PR counts, distinct other-authored PRs with submitted reviews (dismissed included, pending and ordinary comments excluded), and other-authored PRs containing GitHub-linked primary-author non-merge commits. Each person counts once per PR per activity column. Columns overlap; the issue explains that activity counts do not measure size, quality or all work. Review/commit lists are paginated with at most four PRs fetched concurrently; a failed fetch stops publication instead of replacing missing data with zero |
| `scripts/pr-stats.test.js` | Node's built-in tests for attribution, duplicate reviews/commits, pending/dismissed reviews, merge and unlinked authors, pagination calls and failed-fetch publication safety; run `node --test .github/scripts/pr-stats.test.js`. A commit list reaching GitHub's 250-commit cap retains confirmed contributions and marks potentially affected owners' counts as incomplete lower bounds, with the capped PRs listed. Other counts and PRs continue updating; ordinary API failures still stop publication |
| `workflows/pr-stats-review.yml` | A read-only signal on submitted/dismissed reviews, fork reviews included. It checks out no code and passes no artifacts or inputs. Its completed run triggers `pr-stats.yml` through `workflow_run`, where the issue is rebuilt from GitHub records using only default-branch code and a write-capable token |
| `workflows/agents-md.yml` and `scripts/check_agents_md.py` | Fail a PR unless the nearest `AGENTS.md` of every changed file changed too, or the PR description has a skip line for it, and fail it when a folder that needs its own guide has none; re-run when the description is edited |
| `workflows/skills.yml` | Fails a PR when `.claude/skills/` and `.agents/skills/` differ |

## Rules

- `pr-stats.yml` uses `pull_request_target` and `workflow_run` with a token that can write issues. Never check out, install or run a PR's code or consume triggering-run artifacts in it; keep the sparse checkout of `.github` from the default branch and `persist-credentials: false`. The review signal workflow needs only a read-only token; do not give it issue-write access.
- Other workflows run on `pull_request` (`gitleaks.yml` also on push to `main`); `agents-md.yml` and `skills.yml` set `permissions: contents: read`.
- Pass `${{ }}` values into `run:` steps through `env:`, never inline, so a branch or PR name can't inject shell commands.
- Reference actions by major version tag (e.g. `actions/checkout@v4`) and tools by exact version (`GITLEAKS_VERSION`).
- Update `CODEOWNERS` when the team changes; the PR stats script reads its `@user` entries.
- Keep `check_agents_md.py` in step with the root "Keeping the guides current" rules. The folders that need no guide of their own are in its `UNGUIDED_TOP_LEVEL`.
- `check_agents_md.py [BASE] --body "<PR description>"`: BASE defaults to `origin/main`. It compares committed changes (`BASE...HEAD`) only, so commit and fetch first, or uncommitted edits and a stale `origin/main` give wrong results. Changed `AGENTS.md` files need no guide of their own.
- A skip line must start at the beginning of a line, bare or as a `- ` list item, with the guide's path optionally in backticks: `` `app/AGENTS.md`: no change needed because <reason> ``. An indented line or a `*` bullet doesn't count.
- Keep `check_agents_md.py` standard-library only, runnable as `python` locally and as the runner's `python3` in CI, so its workflow needs no setup step.
- Don't add `paths:` filters to required checks: a required check that never runs leaves the PR waiting forever.
- The `AGENTS.md updated` and `Skills in sync` checks block merges only once a branch protection rule on `main` marks them as required (repository settings).
