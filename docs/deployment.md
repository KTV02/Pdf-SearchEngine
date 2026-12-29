# Deployment

By default, pushes to `main` publish images only. To request deployment after each publication, configure the server and environments below, then set the GitHub Actions repository variable `DEPLOY_ON_MAIN` to `true`. Leave it unset to deploy manually. Both paths require approval.

## Flow

| Event | Jobs |
| --- | --- |
| Pull request | `test`, `build` |
| Push to `main` | `test`, `build`, `publish`, then optionally `deploy` after approval |
| Manual `Deploy` workflow | `deploy` for any existing image tag, after approval |
| Tag `vX.Y.Z` on `main` | `release` adds the version tag to the tested `sha-` images |

- `test` lints the deploy scripts and runs the offline test suite without network access.
- `build` builds the three images on native amd64 and arm64 runners and runs the integration suite against them. On `main` it pushes exactly these tested images as `sha-<commit>-<arch>`.
- `publish` combines both architectures into one multi-arch tag `sha-<commit>`. Tags are never overwritten.
- `deploy` runs in the `production` environment, which requires a manual approval in GitHub before the job starts. Until then the job has no secrets and cannot reach the tailnet. Before that, the `request approval` job posts the waiting deploy and the run link to Discord. It uses the separate `notifications` environment, which holds only the webhook and needs no approval. GitHub notifies the reviewer as well; approve under the workflow run's "Review deployments". If the announcement fails, the deploy still waits for approval. A `production` concurrency group lets only one deploy run at a time and never cancels a running one.
- Any other failure in the pipeline, the privacy check or a release is posted to Discord by the separate `Failure notification` workflow, with the failed jobs and the run link. Runs from forks are not reported.

## What happens on the server

`scripts/deploy.sh <tag>` runs on the server and does everything in order:

1. **Preflight, nothing changes yet.** The script checks that the installed deploy bundle matches the release. It validates the Compose configuration together with the local override and refuses published ports beyond loopback, host networking and privileged containers. It pulls the images and waits while uploads, OCR or indexing jobs are queued or running. A cloud sync that is still downloading files does not delay the deploy: it continues after the restart, also if it was started manually.
2. **Remember** the tag of the running backend in `state/previous-tag`.
3. **Switch** with `docker compose up -d --wait`. This waits for the container health checks and times out after 600 seconds by default.
4. **Verify** with `scripts/smoke-test.sh`:
   - the health endpoint answers within a timeout
   - the frontend serves the app
   - published ports listen on loopback only
   - a request without a login is refused
   - every account in the access configuration sees exactly its granted indexes and gets HTTP 403 for every other index
5. **Roll back** to the remembered tag with `scripts/rollback.sh` if step 3 or 4 fails, then run the smoke tests again.
6. **Clean up** images of this app, keeping the last five deployed tags.

The exit code tells the workflow what happened, and `scripts/notify-discord.sh` posts it to Discord:

| Code | Meaning |
| --- | --- |
| 0 | New version is live. |
| 2, 5, 6 | Stopped before switching, nothing changed. 2: a check failed or the image is missing. 5: the deploy bundle needs a review. 6: documents are still being processed. |
| 3 | New version failed, the previous one runs again and passed the smoke tests. |
| 4 | New version failed and the rollback failed too. The message pings the channel. |

All scripts run with `set -euo pipefail` and work by hand on the server, for example `bundle/scripts/rollback.sh` to return to the version deployed before the current one.

## Security model

The pipeline can choose **which** version runs, but not **how** it runs.

- **Network.** The deploy job joins the tailnet as an ephemeral node tagged `tag:ci-pdfsearch`. Tailscale accepts GitHub's OIDC token only for this repository's `production` environment, identified by immutable owner and repository IDs, so no Tailscale secret is stored in GitHub. The tailnet policy allows this tag to reach one TCP port of the deploy server, the CI SSH port (2222 here), and nothing else. The node is removed when the job ends.
- **Server access.** CI uses OpenSSH on its own port. On that port, sshd accepts only the keys in a root-owned file, limited with `from=` to Tailscale's address ranges. It always runs `scripts/ssh-gate.sh` as a forced command, with no TTY, forwarding or SFTP. The gate accepts exactly `deploy <tag>` with a strict tag format. The CI key does not work on any other port, and the normal keys do not work on the CI port. The host key is pinned in the workflow, so the job cannot be redirected to another host.
- **Why not Tailscale SSH.** With Tailscale SSH enabled, `tailscaled` answers port 22 on the tailnet and authorizes by tailnet identity. It has no forced command, and its SFTP subsystem bypasses the login shell. The CI tag therefore gets no Tailscale SSH rule and no access to port 22.
- **What runs.** The Compose files and the deploy scripts come from the reviewed bundle on the server, never from CI. `deploy.sh` compares the bundle with the files at the release commit on GitHub. A release that changes them is not deployed (exit code 5) until the owner reviews and installs the new bundle by hand. An older release on a newer bundle is allowed so that rollbacks keep working. Images come only from `ghcr.io/ktv02/pdf-searchengine-*`.
- **Approval and secrets.** Secrets are stored only in the `production` environment. It accepts deployments from `main` only, requires approval by the maintainer and allows no administrator bypass. The approval also covers manually started deploys. Pull requests from forks get no secrets and no package-write token.
- **Public logs.** Workflow logs of a public repository are public. The scripts print only short, generic status lines. Logins, index names, paths and Compose output go to `state/deploy.log` on the server, which has mode 700. Tailscale runs with `log-mode: quiet`, and GitHub masks the stored secret values.
- **Images.** Images are built on GitHub-hosted runners from a clean checkout of this public repository. Docker build contexts list their inputs explicitly. Images contain no installation data or credentials.

Remaining trust: whoever can push to `main` can change the application code that then runs with access to the documents. Protect the GitHub account with strong two-factor authentication and keep third-party actions pinned to commits.

## One-time setup

### Tailscale

1. Add a tag owner and a single grant to the tailnet policy, where `<deploy-server>` is the server's machine name or a host alias:

   ```json
   "tagOwners": { "tag:ci-pdfsearch": ["autogroup:admin"] },
   "grants": [
     { "src": ["tag:ci-pdfsearch"], "dst": ["<deploy-server>"], "ip": ["tcp:2222"] }
   ],
   "tests": [
     { "src": "tag:ci-pdfsearch", "accept": ["<deploy-server>:2222"], "deny": ["<deploy-server>:22", "<deploy-server>:80", "<deploy-server>:443"] }
   ]
   ```

   Check that no other rule includes the tag. A rule with source `*` or `autogroup:tagged` would include it, while `autogroup:member` does not. Do not add the tag to the `ssh` section and grant it no exit-node or app-connector access.
2. Create a trust credential (OIDC federated identity) with issuer GitHub. Set the subject to the form GitHub signs, which contains the immutable owner and repository IDs: `repo:KTV02@<owner-id>/Pdf-SearchEngine@<repo-id>:environment:production`. Tailscale shows the received subject on the credential page if it does not match. Because of the IDs, a renamed or re-created repository with the same name cannot reuse the credential. Set the scope to auth keys (write) and the tag to `tag:ci-pdfsearch`. Store its client ID and audience as environment secrets `TS_OIDC_CLIENT_ID` and `TS_OIDC_AUDIENCE`.

### Server

Create the deploy directory, for example `~/pdfsearch-deploy`. Put the private `.env` there and, if needed, `compose.override.yaml` with this server's Compose override. Use absolute host paths in both files. Then install the bundle from a reviewed commit:

```sh
curl -fsSO https://raw.githubusercontent.com/KTV02/Pdf-SearchEngine/<commit>/scripts/install-deploy-bundle.sh
bash install-deploy-bundle.sh <commit> ~/pdfsearch-deploy
```

Create a dedicated key pair. Put the public key into a root-owned file, for example `/etc/ssh/pdfsearch-ci/authorized_keys`:

```text
from="<tailnet IPv4 range>,<tailnet IPv6 range>",restrict ssh-ed25519 AAAA... pdfsearch-ci
```

Then add an sshd drop-in, for example `/etc/ssh/sshd_config.d/10-pdfsearch-ci.conf`, and check it with `sudo sshd -t` before reloading:

```text
Port 22
Port 2222
Match LocalPort 2222
    AuthorizedKeysFile /etc/ssh/pdfsearch-ci/authorized_keys
    AuthenticationMethods publickey
    AllowUsers <deploy-user>
    ForceCommand <deploy-dir>/bundle/scripts/ssh-gate.sh
    PermitTTY no
    DisableForwarding yes
    PermitTunnel no
    PermitUserRC no
```

### GitHub

Create the environment `production` and restrict its deployment branches to `main`. Under required reviewers, add yourself. Allow self-review when you are the only maintainer, and turn off administrator bypass. Add these secrets:

| Secret | Content |
| --- | --- |
| `TS_OIDC_CLIENT_ID`, `TS_OIDC_AUDIENCE` | From the Tailscale trust credential |
| `DEPLOY_SSH_KEY` | Private key of the dedicated deploy key pair |
| `DEPLOY_SSH_KNOWN_HOSTS` | The server's host key line for the CI port, for example from `ssh-keyscan -p 2222 <tailnet address>`, checked against the server's own key |
| `DEPLOY_SSH_TARGET` | `ssh://<deploy-user>@<tailnet address>:2222` |
| `DISCORD_WEBHOOK_URL` | Discord channel webhook (optional) |

Create a second environment, `notifications`, restricted to `main` and without required reviewers. Store only `DISCORD_WEBHOOK_URL` there, the same webhook again, so the approval request can be announced before the production secrets are released. The `Failure notification` workflow uses it as well.

After the first push to `main`, set the three `pdf-searchengine-*` packages to public in GitHub Packages so the server can pull without credentials.

## Updating the bundle

When a release changes the Compose files or the deploy scripts, the automatic deploy stops with exit code 5 and nothing changes. Review and install the new bundle on the server, then start the `Deploy` workflow for that tag:

```sh
bash ~/pdfsearch-deploy/bundle/scripts/install-deploy-bundle.sh <commit> ~/pdfsearch-deploy
```

The installer shows the diff and asks before replacing anything. It keeps the previous bundle in `bundle.prev`.

## Changes that keep rollbacks possible

A rollback starts the previous images on the same data. That works only if the previous version can still read what the new version wrote. Change data in two releases:

1. **Expand.** Add new JSON keys, settings, files or index fields next to the old ones. The new code reads the new form and falls back to the old one. It writes both forms, or only additions that old code ignores. Give new environment variables defaults in `app/docker-compose.yml`.
2. **Contract.** Remove the old form in a later release, after the expanded release has run without needing a rollback.

For this application this means:

- Never rename or remove a key in the access configuration, document metadata, storage, cloud or coordinator state files in the same release that starts writing a new key.
- Never move or rename index, document or mail state directories in one step.
- For a Whoosh schema change, add fields as optional. Write a rebuilt index next to the current one and switch to it in a later release; do not rewrite the live index in place.
- Use a new `IMAGE_TAG` instead of moving an existing one, so the previous tag always points at the code that matches the data.
