const assert = require('node:assert/strict');
const { test } = require('node:test');
const approve = require('./pr-approval.cjs');
const review = require('./pr-review.cjs');

const repo = { owner: 'example', repo: 'lab' };
const full_name = 'example/lab';
const pr = {
  state: 'open', draft: false, changed_files: 1,
  head: { sha: 'head', repo: { full_name } },
  base: { ref: 'main', sha: 'base', repo: { full_name } },
};
const run = {
  id: 100, event: 'pull_request', status: 'completed', conclusion: 'success',
  path: '.github/workflows/quality.yml', head_sha: 'head',
  head_repository: { full_name }, pull_requests: [{ number: 7, base: { sha: 'base' } }],
  html_url: 'https://github.com/example/lab/actions/runs/100',
};
const doc = { filename: 'docs/guide.md', status: 'modified', patch: '+Updated text' };

function fixture(payload, files = [doc], latest = pr, mode = '100644') {
  const submitted = [];
  let reads = 0;
  return {
    submitted,
    args: {
      context: { repo, payload },
      core: { notice() {} },
      github: { rest: {
        git: {
          getCommit: async () => ({ data: { tree: { sha: 'tree' } } }),
          getTree: async () => ({ data: { tree: [{ path: doc.filename, type: 'blob', mode }] } }),
        },
        pulls: {
        get: async () => ({ data: reads++ ? latest : pr }),
        listFiles: async () => ({ data: files }),
        createReview: async review => submitted.push(review),
      } } },
    },
  };
}

test('approves documentation only after successful CI for the exact revision', async () => {
  const { args, submitted } = fixture({ workflow_run: run });
  await approve(args);
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0].event, 'APPROVE');
  assert.equal(submitted[0].commit_id, 'head');
});

test('rejects source, workflow, renamed, removed, and incomplete file lists', async () => {
  for (const files of [
    [{ ...doc, filename: 'lab/orders.py' }],
    [{ ...doc, filename: '.github/workflows/quality.yml' }],
    [{ ...doc, status: 'renamed', previous_filename: 'lab/orders.py' }],
    [{ ...doc, status: 'removed' }],
    [{ ...doc, patch: undefined }],
    [],
  ]) {
    const { args, submitted } = fixture({ workflow_run: run }, files);
    await approve(args);
    assert.deepEqual(submitted, []);
  }
});

test('rejects symlinks even when the path looks like documentation', async () => {
  const { args, submitted } = fixture({ workflow_run: run }, [doc], pr, '120000');
  await approve(args);
  assert.deepEqual(submitted, []);
});

test('rejects failing, fork, push, unrelated, and stale runs', async () => {
  for (const change of [
    { conclusion: 'failure' },
    { head_repository: { full_name: 'someone/lab' } },
    { event: 'push' },
    { path: '.github/workflows/another.yml' },
    { pull_requests: [] },
    { head_sha: 'old' },
    { pull_requests: [{ number: 7, base: { sha: 'old' } }] },
  ]) {
    const { args, submitted } = fixture({ workflow_run: { ...run, ...change } });
    await approve(args);
    assert.deepEqual(submitted, []);
  }
});

test('rejects a head change between eligibility check and approval', async () => {
  const latest = { ...pr, head: { ...pr.head, sha: 'new' } };
  const { args, submitted } = fixture({ workflow_run: run }, [doc], latest);
  await approve(args);
  assert.deepEqual(submitted, []);
});

test('AI reviewer skips missing or oversized diffs', () => {
  assert.equal(review.reviewInput([], 1), null);
  assert.equal(review.reviewInput([{ ...doc, patch: undefined }], 1), null);
  assert.equal(review.reviewInput([{ ...doc, patch: 'a'.repeat(60_001) }], 1), null);
  assert.match(review.reviewInput([doc], 1), /Updated text/);
});

test('AI output is posted as an advisory comment on the reviewed commit', async t => {
  const old = process.env.OPENAI_API_KEY;
  process.env.OPENAI_API_KEY = 'test-key';
  t.after(() => {
    if (old === undefined) delete process.env.OPENAI_API_KEY;
    else process.env.OPENAI_API_KEY = old;
  });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://api.openai.com/v1/responses');
    const request = JSON.parse(options.body);
    assert.equal(request.store, false);
    assert.match(request.input, /Updated text/);
    return {
      ok: true,
      json: async () => ({
        status: 'completed',
        output: [{ content: [{ type: 'output_text', text: '~~~\nFinding: missing example' }] }],
      }),
    };
  });

  const { args, submitted } = fixture({ pull_request: { number: 7, head: pr.head } });
  await review(args);
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0].event, 'COMMENT');
  assert.equal(submitted[0].commit_id, 'head');
  assert.equal(submitted[0].body.match(/~~~/g).length, 2);
});
