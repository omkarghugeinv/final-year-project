# Innovation setup

The existing workspace domain and login gateway serve /innovation.html. Keep app and innovation internal; publish only the gateway. The API takes the signed-in email from OAuth2 Proxy's X-Forwarded-Email header. Keep proxy user-header forwarding and stripping of incoming user-supplied authentication headers enabled.

## Coolify settings

Add these variables to the workspace Compose resource, then redeploy it. Preserve the existing login and module settings.

| Variable | Value |
| --- | --- |
| COOLIFY_API_URL | HTTPS URL of your actual Coolify installation ending in /api/v1 |
| COOLIFY_TOKEN | Server-side API token scoped to the student hosting team with application creation and deployment access. Enable API access in Coolify. |
| COOLIFY_PROJECT_UUID | Coolify project for student applications |
| COOLIFY_SERVER_UUID | Target server enrolled in Coolify. Use an isolated student build/runtime machine outside the workspace and identity network for untrusted projects. |
| COOLIFY_ENVIRONMENT | Existing environment name, defaults to production |
| COOLIFY_GITHUB_APP_UUID | For ZIP uploads, Coolify's GitHub App source UUID with read access to the staging repository |
| ZIP_STAGING_REPO | For ZIP uploads, a dedicated private GitHub repository in owner/repository form |
| ZIP_STAGING_TOKEN | Server-side fine-grained GitHub token with Contents read/write only on that private repository |

Disable GitHub Actions in the staging repository before allowing uploads. Give only department operators access to that repository. Uploads become separate branches accessible to staging repository readers. Remove old branches and unused Coolify resources when retiring projects. Student projects must not receive workspace secrets or share its Docker network. For an initial pilot use trusted projects while configuring server isolation and capacity.

## First deployment

Sign in to the workspace, open Innovation, select a public GitHub URL or ZIP, and enter a project name, build method and listening port. Use Static website and port 80 for a folder containing index.html. Dockerfile projects should have their Dockerfile at the source root. The ZIP importer accepts a single wrapping directory. Keep dependencies, .git directories, workflows and secrets out of archives. Public GitHub submissions use the selected branch. ZIPs use the staging branch created by the backend. Both create a dedicated Coolify application with immediate deployment requested.

Accepted by Coolify confirms application creation. Check build logs, runtime state and generated domain in Coolify using the UUID shown in the student's history. If a request times out, check Coolify for the generated application before resubmitting. After a backend interruption a pending row may require operator reconciliation. The workspace does not automatically remove hosted applications.
