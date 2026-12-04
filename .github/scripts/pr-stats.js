// Rebuilds the pinned "PR stats" issue with the pull requests each codeowner
// has opened, reviewed or contributed commits to. Run by pr-stats.yml through
// actions/github-script.

const fs = require('fs');

const MARKER = '<!-- pr-stats -->';
const TITLE = 'PR stats';
const CODEOWNERS = '.github/CODEOWNERS';

// Every @user named in CODEOWNERS, in file order. Teams (@org/team) and email
// owners are skipped since they aren't PR authors.
function parseCodeowners(text) {
  const owners = new Map();
  for (const line of text.split('\n')) {
    const tokens = line.replace(/#.*/, '').trim().split(/\s+/).slice(1);
    for (const token of tokens) {
      if (!/^@[^/]+$/.test(token)) continue;
      const login = token.slice(1);
      if (!owners.has(login.toLowerCase())) owners.set(login.toLowerCase(), login);
    }
  }
  return [...owners.values()];
}

// One entry per codeowner, including those with no pull requests yet. Logins
// match case-insensitively; PRs by anyone else aren't counted.
function tally(pulls, owners, activity = new Map()) {
  const users = new Map(owners.map((login) => [login.toLowerCase(), {
    login, raised: 0, merged: 0, reviewed: new Set(), contributed: new Set(), incompleteCommits: new Set(),
  }]));
  for (const pr of pulls) {
    const author = pr.user?.login?.toLowerCase();
    const user = users.get(author);
    if (user) {
      user.raised += 1;
      if (pr.merged_at) user.merged += 1;
    }
    const { reviews = [], commits = [], commitAttributionIncomplete = false } = activity.get(pr.number) || {};
    if (commitAttributionIncomplete) {
      // Unknown authors beyond the cap could include any other codeowner.
      for (const [login, owner] of users) {
        if (login !== author) owner.incompleteCommits.add(pr.number);
      }
    }
    for (const review of reviews) {
      const login = review.user?.login?.toLowerCase();
      // Dismissed reviews still represent submitted work; pending drafts do not.
      if (!review.submitted_at || !['APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED'].includes(review.state)) continue;
      if (login !== author) users.get(login)?.reviewed.add(pr.number);
    }
    for (const commit of commits) {
      const login = commit.author?.login?.toLowerCase();
      // GitHub-linked primary authors only, excluding branch-integration merges.
      if (Array.isArray(commit.parents) && commit.parents.length <= 1 && login !== author) {
        users.get(login)?.contributed.add(pr.number);
      }
    }
  }
  return users;
}

async function collectActivity(github, owner, repo, pulls) {
  const activity = new Map();
  let next = 0;
  // Bound API concurrency; paginate both lists so older reviews are not lost.
  async function worker() {
    while (next < pulls.length) {
      const pr = pulls[next++];
      const params = { owner, repo, pull_number: pr.number, per_page: 100 };
      const reviews = await github.paginate(github.rest.pulls.listReviews, params);
      const commits = await github.paginate(github.rest.pulls.listCommits, params);
      // Keep confirmed authorship, but flag possible truncation rather than
      // presenting it as complete or blocking unrelated columns forever.
      activity.set(pr.number, {
        reviews, commits,
        ...(commits.length >= 250 ? { commitAttributionIncomplete: true } : {}),
      });
    }
  }
  await Promise.all(Array.from({ length: Math.min(4, pulls.length) }, worker));
  return activity;
}

function render(users) {
  const ordered = [...users.values()]
    .sort((a, b) => b.raised - a.raised || b.merged - a.merged || a.login.localeCompare(b.login));
  const rows = ordered
    .map((u) => `| ${u.login} | ${u.raised} | ${u.merged} | ${u.reviewed.size} | ${u.incompleteCommits.size ? `At least ${u.contributed.size} (incomplete)` : u.contributed.size} |`);
  const references = (numbers) => [...numbers].sort((a, b) => a - b).map((n) => `#${n}`).join(', ') || 'None';
  const capped = new Set(ordered.flatMap((u) => [...u.incompleteCommits]));
  return [
    MARKER,
    'GitHub activity per codeowner, rebuilt by the `PR stats` workflow. Edits to this issue are overwritten.',
    '',
    '| Codeowner | PRs opened | Authored PRs merged | Other PRs reviewed | Other PRs contributed commits to |',
    '| --- | ---: | ---: | ---: | ---: |',
    ...rows,
    ...(capped.size ? [
      '',
      `**Incomplete commit attribution:** ${references(capped)} reached GitHub's 250-commit listing limit. Affected counts are lower bounds, not complete totals. Authored-PR and review counts still update normally. Inspect the full history of those PRs to attribute any unlisted commits.`,
    ] : []),
    '',
    'Each review/contribution column counts distinct PRs authored by someone else, once per person per column. Columns overlap and must not be added into a score.',
    '',
    '- **Other PRs reviewed:** submitted approvals, requests for changes, and comment reviews, including reviews later dismissed; pending reviews and ordinary issue comments are excluded.',
    '- **Other PRs contributed commits to:** PRs containing a non-merge commit whose primary author GitHub links to that person. The committer, merge commits, coauthor trailers, and title/description edits are not counted. Unlinked authors cannot be attributed.',
    '- **Authored PRs merged:** merged PRs opened by that person, not merges performed by that person. Activity is considered across open, closed and merged PRs; an unmerged contribution is not necessarily shipped code.',
    '',
    'These counts summarize GitHub activity, not contribution size or quality. They do not capture all testing, documentation, coordination, or work completed outside GitHub. Review and commit records can be inspected in each PR; compare the actual work rather than treating these counts as a ranking.',
    '',
    '<details>',
    '<summary>PRs included in the review and commit-contribution counts</summary>',
    '',
    ...ordered.map((u) => `- **${u.login}** — reviewed: ${references(u.reviewed)}; contributed commits: ${references(u.contributed)}.${u.incompleteCommits.size ? ` Commit attribution may be incomplete for ${references(u.incompleteCommits)}.` : ''}`),
    '',
    '</details>',
  ].join('\n');
}

async function findOrCreateIssue({ github, context, core }) {
  const { owner, repo } = context.repo;
  const issues = await github.paginate(github.rest.issues.listForRepo, { owner, repo, state: 'open', per_page: 100 });
  const existing = issues.find((i) => !i.pull_request && (i.body || '').startsWith(MARKER));
  if (existing) return existing;

  const { data: created } = await github.rest.issues.create({ owner, repo, title: TITLE, body: MARKER });
  try {
    await github.graphql('mutation($id: ID!) { pinIssue(input: { issueId: $id }) { issue { id } } }', { id: created.node_id });
  } catch (err) {
    core.warning(`Created issue #${created.number} but could not pin it; pin it by hand. ${err.message}`);
  }
  return created;
}

module.exports = async ({ github, context, core }) => {
  const { owner, repo } = context.repo;
  const owners = parseCodeowners(fs.readFileSync(CODEOWNERS, 'utf8'));
  if (owners.length === 0) throw new Error(`No @user owners found in ${CODEOWNERS}.`);
  const pulls = await github.paginate(github.rest.pulls.list, { owner, repo, state: 'all', per_page: 100 });
  // Fetch everything before publishing: an API failure must not overwrite the issue
  // with missing reviews or commits presented as zero contributions.
  const activity = await collectActivity(github, owner, repo, pulls);
  const body = render(tally(pulls, owners, activity));
  const issue = await findOrCreateIssue({ github, context, core });
  if (issue.body !== body) {
    await github.rest.issues.update({ owner, repo, issue_number: issue.number, body });
  }
  core.info(`Updated issue #${issue.number} for ${owners.length} codeowners from ${pulls.length} pull requests.`);
};

module.exports.parseCodeowners = parseCodeowners;
module.exports.tally = tally;
module.exports.render = render;
module.exports.collectActivity = collectActivity;
