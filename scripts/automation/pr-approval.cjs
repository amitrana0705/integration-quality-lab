const MAX_FILES = 30;
const DOC_PATH = /^(?:README\.md|docs\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_-]+\.md)$/;

function eligibleFiles(files, changedFiles) {
  return changedFiles > 0 && changedFiles <= MAX_FILES && files.length === changedFiles
    && files.every(file => DOC_PATH.test(file.filename)
      && ['added', 'modified'].includes(file.status) && !file.previous_filename
      && typeof file.patch === 'string');
}

function eligibleRun(run, repo) {
  return run.event === 'pull_request' && run.status === 'completed' && run.conclusion === 'success'
    && run.path === '.github/workflows/quality.yml'
    && run.head_repository?.full_name === repo && run.pull_requests.length === 1;
}

function matches(pr, run, repo) {
  return pr.state === 'open' && !pr.draft && pr.base.ref === 'main'
    && pr.head.repo?.full_name === repo && pr.base.repo.full_name === repo
    && pr.head.sha === run.head_sha && pr.base.sha === run.pull_requests[0].base.sha;
}

async function run({ github, context, core }) {
  const ci = context.payload.workflow_run;
  const repo = `${context.repo.owner}/${context.repo.repo}`;
  if (!eligibleRun(ci, repo)) return;

  const args = { ...context.repo, pull_number: ci.pull_requests[0].number };
  const { data: pr } = await github.rest.pulls.get(args);
  if (!matches(pr, ci, repo)) return;

  const { data: files } = await github.rest.pulls.listFiles({ ...args, per_page: MAX_FILES });
  if (!eligibleFiles(files, pr.changed_files)) {
    core.notice('Automatic approval is limited to additions or edits to Markdown documentation.');
    return;
  }

  const { data: commit } = await github.rest.git.getCommit({ ...context.repo, commit_sha: pr.head.sha });
  const { data: tree } = await github.rest.git.getTree({
    ...context.repo, tree_sha: commit.tree.sha, recursive: 'true',
  });
  const regularFiles = new Set(tree.tree.filter(entry => entry.type === 'blob' && entry.mode === '100644')
    .map(entry => entry.path));
  if (tree.truncated || !files.every(file => regularFiles.has(file.filename))) return;

  const { data: latest } = await github.rest.pulls.get(args);
  if (!matches(latest, ci, repo) || latest.changed_files !== pr.changed_files) return;
  await github.rest.pulls.createReview({
    ...args,
    commit_id: latest.head.sha,
    event: 'APPROVE',
    body: `Documentation-only changes passed Integration quality ([run ${ci.id}](${ci.html_url})).`,
  });
}

module.exports = Object.assign(run, { eligibleFiles, eligibleRun, matches });
