# Pull request automation

The two workflows run independently. The AI reviewer posts advisory findings. The approval workflow independently evaluates the changed files and the Integration quality run for that PR revision.

## Enable the AI reviewer

Create an Actions secret named `OPENAI_API_KEY` and set the Actions repository variable `AI_PR_REVIEW` to `true`. Open a same-repository PR targeting `main`, reopen it, mark it ready for review, or push a new commit. The reviewer sends the visible file diffs to the OpenAI API and posts a single GitHub review comment for that run. It uses `gpt-4.1-mini` and requires an OpenAI API account with access to that model.

Use the reviewer only for diffs you can share with the configured provider. The reviewer skips draft and fork PRs, and limits each request to 60 files and 60 KB. GitHub may omit some file patches. Model findings are advisory.

## Enable documentation approval

After these workflows are on `main`:

1. Under **Settings → Actions → General → Workflow permissions**, enable **Allow GitHub Actions to create and approve pull requests**.
2. Set the Actions repository variable `DOCS_AUTO_APPROVAL` to `true`.
3. Configure the `main` branch protection rules to require the Integration quality job if you want CI to gate all merges. If you also require approvals, enable **Dismiss stale pull request approvals when new commits are pushed**.

A same-repository PR to `main` is eligible after a successful Integration quality run for its current head and base, provided every changed file is an addition or modification to `README.md` or a Markdown file under `docs/`. Renames, deletions, larger file lists, and changes to code, contracts, or workflow configuration require manual review. GitHub branch rules determine which approvals count. The workflow never calls the merge API.

Both workflows check out the trusted base or default branch revision. They read PR information through the GitHub API and do not execute PR code with their write token. The approval workflow does not download CI artifacts or use the model's output to decide eligibility.

Run the policy tests locally with Node.js 20 or newer.

```bash
node --test scripts/automation/pr-agents.test.cjs
```
