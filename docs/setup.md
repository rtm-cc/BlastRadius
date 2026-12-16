# Setup & Deployment Guide

This guide covers initial repository setup, required secrets, and deployment configurations for BlastRadius.

---

## 1. Initial GitHub Setup

1. **Repository Secrets**:
   - Go to **Settings → Secrets and variables → Actions → New repository secret**.
   - Set `models.curation_provider` in `config/settings.yaml` to `opencode` (the default) or `openrouter`. This setting selects the provider even when both secrets are present.
   - Add `OPENCODE_API_KEY` for OpenCode Go curation with DeepSeek V4.1 Flash, or `OPENROUTER_API_KEY` for OpenRouter curation. The OpenRouter key also enables the configured web-search sources.
   - `ARCHIVE_DEPLOY_KEY`: SSH private key for the repository Deploy Key, allowing the daily digest bot to push `archive/` commits while bypassing the pull request approval rule with zero personal tokens.

2. **GitHub Pages Deployment**:
   - Go to **Settings → Pages**.
   - Under **Build and deployment → Source**, select **GitHub Actions**.

3. **Branch Protection (Repository Ruleset)**:
   - Configured via **Settings → Rules → Rulesets** on `main` (`~DEFAULT_BRANCH`).
   - Requires 1 approving review on pull requests with stale review dismissal.
   - Deletion and force-pushes are blocked.
   - The **Bypass List** grants bypass permissions to **Organization Admin**, **Repository Admin**, and the **DeployKey** (`ARCHIVE_DEPLOY_KEY`).

---

OpenCode lists DeepSeek V4.1 Flash under the Global region. Go is designed for
coding-agent traffic, so verify your account can run a BlastRadius dry run
before switching the scheduled workflow. [OpenCode Go](https://opencode.ai/docs/console/go)

## 2. Workflow Triggers & Execution

The primary workflow is located at `.github/workflows/board.yml`:

| Trigger | Description | Jobs Executed |
| :--- | :--- | :--- |
| **Scheduled (06:10, 07:40, 10:10 UTC)** | Daily curation and site deployment. Subsequent slots exit in seconds if today is already published. | `lint`, `typecheck`, `security`, `test`, `digest`, `pages` |
| **Workflow Dispatch ("curate" checked)** | Manual run to curate today's stories and update the archive. | `lint`, `typecheck`, `security`, `test`, `digest`, `pages` |
| **Workflow Dispatch ("curate" unchecked)** | Recompiles and redeploys the site from existing archive files without calling the LLM. | `lint`, `typecheck`, `security`, `test`, `pages` |
| **Push to `main`** | Triggered when config, code, or archives are pushed. Redeploys site immediately. | `lint`, `typecheck`, `security`, `test`, `pages` |
| **Pull Request** | Validates code style, types, secrets, and test suite. | `lint`, `typecheck`, `security`, `test` |

---

## 3. External Daily Runner (GitLab Webhook)

Because GitHub's scheduled cron runners can occasionally experience queue delays under platform load, an external scheduler can trigger the workflow via the GitHub API:
- Endpoint: `POST /repos/{owner}/{repo}/actions/workflows/board.yml/dispatches`
- Payload: `{"ref": "main", "inputs": {"curate": true, "only_if_due": true}}`
- When `only_if_due: true` is passed, the job immediately exits if today's YAML archive already exists.
