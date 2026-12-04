const { test } = require('node:test');
const assert = require('node:assert/strict');
const stats = require('./pr-stats');

const submitted = (login, state = 'APPROVED') => ({
  user: { login }, state, submitted_at: state === 'PENDING' ? null : '2026-12-04T00:00:00Z',
});
const commit = (login, parents = 1) => ({
  author: login ? { login } : null, parents: Array.from({ length: parents }, () => ({})),
});

test('deduplicates owners and skips team owners and commented entries', () => {
  assert.deepEqual(stats.parseCodeowners('* @Alice @org/team\n* @alice @Bob # @Ignored'), ['Alice', 'Bob']);
});

test('counts authored PRs separately from distinct reviews and commits on other PRs', () => {
  const pulls = [
    { number: 1, user: { login: 'Alice' }, merged_at: '2026-12-04' },
    { number: 2, user: { login: 'Bob' }, merged_at: null },
    { number: 3, user: { login: 'Outside' }, merged_at: null },
  ];
  const activity = new Map([
    [1, { reviews: [submitted('Bob'), submitted('bob', 'CHANGES_REQUESTED'), submitted('Alice')],
      commits: [commit('Bob'), commit('bob'), commit('Alice')] }],
    [2, { reviews: [submitted('Alice', 'DISMISSED'), submitted('Alice'), submitted('Ignored')],
      commits: [commit('Alice', 0), commit('Bob'), commit('Ignored')] }],
    [3, { reviews: [submitted('Alice', 'COMMENTED')], commits: [commit('Alice')] }],
  ]);
  const users = stats.tally(pulls, ['Alice', 'Bob', 'Zero'], activity);
  const alice = users.get('alice');
  assert.equal(alice.raised, 1);
  assert.equal(alice.merged, 1);
  assert.deepEqual([...alice.reviewed], [2, 3]);
  assert.deepEqual([...alice.contributed], [2, 3]);
  assert.deepEqual([...users.get('bob').reviewed], [1]);
  assert.deepEqual([...users.get('bob').contributed], [1]);
  assert.equal(users.get('bob').merged, 0);
  assert.equal(users.get('zero').reviewed.size, 0);
  assert.match(stats.render(users), /\| Alice \| 1 \| 1 \| 2 \| 2 \|/);
  assert.match(stats.render(users), /Columns overlap and must not be added into a score/);
  assert.match(stats.render(users), /\*\*Alice\*\* — reviewed: #2, #3; contributed commits: #2, #3/);
});

test('does not attribute pending reviews, merge commits, committers or unlinked authors', () => {
  const users = stats.tally([{ number: 1, user: { login: 'Bob' } }], ['Alice'], new Map([
    [1, { reviews: [submitted('Alice', 'PENDING'), { user: { login: 'Alice' }, state: 'APPROVED' }],
      commits: [commit('Alice', 2), commit(null), { ...commit('Bob'), committer: { login: 'Alice' } }] }],
  ]));
  assert.equal(users.get('alice').reviewed.size, 0);
  assert.equal(users.get('alice').contributed.size, 0);
});

test('paginates reviews and commits for every PR and handles an empty repository', async () => {
  const calls = [];
  const github = {
    rest: { pulls: { listReviews: 'reviews', listCommits: 'commits' } },
    paginate: async (route, params) => {
      calls.push([route, params]);
      return route === 'reviews' ? [submitted('Alice')] : [commit('Alice')];
    },
  };
  const pulls = Array.from({ length: 9 }, (_, i) => ({ number: i + 1 }));
  const activity = await stats.collectActivity(github, 'owner', 'repo', pulls);
  assert.equal(activity.size, 9);
  assert.equal(calls.length, 18);
  for (const pr of pulls) {
    for (const route of ['reviews', 'commits']) {
      assert.ok(calls.some(([r, p]) => r === route && p.pull_number === pr.number && p.per_page === 100));
    }
  }
  assert.deepEqual(activity.get(9), { reviews: [submitted('Alice')], commits: [commit('Alice')] });
  assert.equal((await stats.collectActivity(github, 'owner', 'repo', [])).size, 0);
});

test('an activity API failure prevents any issue creation or update', async () => {
  let writes = 0;
  const pulls = [{ number: 1, user: { login: 'Alice' } }];
  const github = {
    rest: {
      pulls: { list: 'pulls', listReviews: 'reviews', listCommits: 'commits' },
      issues: { create: () => { writes++; }, update: () => { writes++; } },
    },
    paginate: async (route) => {
      if (route === 'pulls') return pulls;
      throw new Error('rate limit');
    },
  };
  await assert.rejects(stats({ github, context: { repo: { owner: 'owner', repo: 'repo' } }, core: {} }), /rate limit/);
  assert.equal(writes, 0);
});

test('a capped PR preserves known activity and does not stop other PRs being collected', async () => {
  const github = {
    rest: { pulls: { listReviews: 'reviews', listCommits: 'commits' } },
    paginate: async (route, { pull_number }) => route === 'reviews' ? [submitted('Alice')]
      : Array.from({ length: pull_number === 7 ? 250 : 1 }, () => commit('Alice')),
  };
  const pulls = [{ number: 7, user: { login: 'Bob' }, merged_at: '2026-12-04' },
    { number: 8, user: { login: 'Bob' } }];
  const activity = await stats.collectActivity(github, 'owner', 'repo', pulls);
  assert.equal(activity.size, 2);
  assert.equal(activity.get(7).commitAttributionIncomplete, true);
  assert.equal(activity.get(7).commits.length, 250);
  assert.equal(activity.get(8).commitAttributionIncomplete, undefined);
  const users = stats.tally(pulls, ['Alice', 'Bob'], activity);
  assert.deepEqual([...users.get('alice').incompleteCommits], [7]);
  assert.deepEqual([...users.get('alice').contributed], [7, 8]);
  assert.equal(users.get('bob').incompleteCommits.size, 0);
  const body = stats.render(users);
  assert.match(body, /\| Alice \| 0 \| 0 \| 2 \| At least 2 \(incomplete\) \|/);
  assert.match(body, /\| Bob \| 2 \| 1 \| 0 \| 0 \|/);
  assert.match(body, /Incomplete commit attribution:\*\* #7/);
});

test('updates the existing stats issue even when a PR reaches the commit cap', async () => {
  let updated;
  const github = {
    rest: {
      pulls: { list: 'pulls', listReviews: 'reviews', listCommits: 'commits' },
      issues: { listForRepo: 'issues', update: async (params) => { updated = params; } },
    },
    paginate: async (route) => ({
      pulls: [{ number: 7, user: { login: 'someone-else' } }],
      reviews: [submitted('OlesiaLaz')], commits: Array.from({ length: 250 }, () => commit('OlesiaLaz')),
      issues: [{ number: 12, body: '<!-- pr-stats -->\nold counts' }],
    })[route],
  };
  await stats({ github, context: { repo: { owner: 'owner', repo: 'repo' } }, core: { info() {} } });
  assert.equal(updated.issue_number, 12);
  assert.match(updated.body, /\| OlesiaLaz \| 0 \| 0 \| 1 \| At least 1 \(incomplete\) \|/);
  assert.match(updated.body, /reached GitHub's 250-commit listing limit/);
});
