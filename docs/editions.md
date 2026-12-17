# Public core and private edition

This repository is the public core under the AGPL. The copyright holder develops a private edition in a separate private repository. It contains the complete history of this repository plus its own components.

Changes flow in one direction only:

```mermaid
flowchart LR
  Core[Public core] -- merge --> Private[Private edition]
```

- General features, fixes and extension points go into the public core first. The private edition then merges `main`. This keeps both compatible without copying code.
- Private components live only in the private repository, in the locations listed under `private_paths` in `.privacy-policy.json`.
- The core must run without the private components.

## Protection against publishing by mistake

The pre-push hook rejects every push whose commits, including all their ancestors, touched a path in `private_paths`. The only exception is the one GitHub repository named in the local Git setting of a private checkout:

```sh
git config --local privacy.privateRepository OWNER/PRIVATE-REPOSITORY
```

Without this setting no repository is allowed. The `Publication privacy` workflow runs the same check in the public repository. It reports a mistake only after a push, so the local hook has to be installed in every checkout. It cannot stop `--no-verify` or an upload through the website, and it recognizes components by path. Put new private components in the listed locations.
