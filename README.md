# gitlab-mirror

Periodic mirror of a GitHub organization (including private repos) to a self-hosted
GitLab group. Branches and tags only. Maintains a local bare clone per repo in `./data/repos`.

## Usage

```bash
cp .env.example .env      # fill in required variables
docker compose up -d --build
docker compose logs -f
```

## Required variables

| Variable | Description |
|---|---|
| `GITHUB_ORG` | GitHub organization to replicate |
| `GITHUB_TOKEN` | PAT with read access to repos (classic: scope `repo`; fine-grained: Contents + Metadata in read mode). If the org uses SSO, authorize the token |
| `GITLAB_URL` | Base URL of your GitLab instance, without trailing slash |
| `GITLAB_TOKEN` | GitLab PAT with `api` scope and permission to create projects in the target group |

## Optional variables

| Variable | Default | Description |
|---|---|---|
| `GITLAB_GROUP` | value of `GITHUB_ORG` | Target group in GitLab (must exist; supports `group/subgroup`) |
| `GITHUB_URL` | `https://github.com` | Change for GitHub Enterprise Server |
| `GITHUB_API` | derived from `GITHUB_URL` | GitHub API URL |
| `GITLAB_VERIFY_SSL` | `true` | `false` if using self-signed certificate |
| `SYNC_INTERVAL_SECONDS` | `600` | Time between cycle starts |
| `WORKERS` | `4` | Repos in parallel. `1` = one at a time, `8` = eight at once |
| `INCLUDE_ARCHIVED` | `true` | Include archived repos |
| `INCLUDE_REPOS` | `*` | Comma-separated glob patterns of repos to replicate (e.g. `zas-*,onlizas-*`). Case-insensitive |
| `EXCLUDE_REPOS` | empty | Comma-separated names or glob patterns of repos to skip. Wins over `INCLUDE_REPOS` |
| `GIT_TIMEOUT_SECONDS` | `1800` | Timeout per git command |
| `RETRIES` | `2` | Retries per repo if it fails |

## Behavior

- New repos on GitHub are automatically created (private) in the GitLab group.
- If a cycle takes longer than the interval, the next one starts when it finishes (they never overlap).
- Last cycle result in `data/status.json`.
- Repo filters are matched against the GitHub name (`*`, `?`, `[abc]`). A pattern that matches nothing logs a warning.
- Repos that stop matching the filters are **not** removed from GitLab or `data/repos`; they just stop being synced.
- Empty repos are created in GitLab but nothing is pushed until they have commits.
- GitHub names invalid for GitLab (e.g., `.github`) are normalized (`github`).
- Repos deleted on GitHub are **not** deleted in GitLab (only branches and tags are synced).
- To force re-cloning a corrupt repo: delete `data/repos/<repo>.git`.

## Docker network

If your GitLab runs in another `docker-compose`, join this container to the same network by uncommenting
the `networks` block in `docker-compose.yml`, and use the internal name in `GITLAB_URL`.
