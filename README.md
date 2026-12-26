<p align="center">
  <img src="img/logo@2x.png" alt="git-ha-ppens logo" width="200">
</p>

<h1 align="center">git-ha-ppens</h1>

<p align="center">
  <strong>GitOps for Home Assistant — right from your UI.</strong>
</p>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge" alt="HACS Custom"></a>
  <a href="https://github.com/manuveli/git-ha-ppens/releases"><img src="https://img.shields.io/github/v/release/manuveli/git-ha-ppens?style=for-the-badge" alt="GitHub Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge" alt="License: MIT"></a>
  <a href="https://www.home-assistant.io/"><img src="https://img.shields.io/badge/HA-2024.11+-blue?style=for-the-badge" alt="Home Assistant 2024.11+"></a>
</p>

<p align="center">
  <a href="https://www.buymeacoffee.com/manuveli"><img src="https://img.shields.io/badge/Support-Buy%20me%20a%20coffee-fdd734?logo=buy-me-a-coffee" alt="Buy me a Coffee"></a>
  <a href="https://github.com/sponsors/manuveli"><img src="https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-ea4aaa?logo=github-sponsors" alt="GitHub Sponsors"></a>
</p>

<p align="center">
  <strong>GitOps for Home Assistant.</strong> Edit your config in VS Code or directly on GitHub, push the changes, and your HA instance pulls them automatically. Roll back any breaking change directly from the Home Assistant UI. Review config changes in a pull request before they ever reach your live system.<br><br>
  git-ha-ppens brings native git directly into Home Assistant — auto-commit on file change, auto-push to your remote, and <strong>auto-pull</strong> when new commits arrive. All configured through the UI, no command line needed.
</p>

---

## 📥 Installation

### Prerequisites

> **Requirements:**
> - 🏠 Home Assistant **2024.11** or later
> - 🔧 **Git** available to the Home Assistant Core runtime
>
> The Home Assistant Core image used by Home Assistant OS and the official Home
> Assistant Container image already include Git, so no separate installation is
> normally required. git-ha-ppens checks for Git during setup. Custom container
> images must include Git in the Home Assistant Core image itself.

### HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=manuveli&repository=git-ha-ppens&category=integration)

1. Make sure [HACS](https://hacs.xyz/) is installed
2. Click the badge above — or go to **HACS → Integrations → ⋮ → Custom repositories** and add:
   ```
   https://github.com/manuveli/git-ha-ppens
   ```
   with category **Integration**
3. Search for **git-ha-ppens** and click **Install**
4. **Restart** Home Assistant
5. Go to **Settings → Devices & Services → Add Integration** and search for **git-ha-ppens**

### Manual Installation

1. Download the latest release from the [Releases](https://github.com/manuveli/git-ha-ppens/releases) page
2. Copy the `custom_components/git_ha_ppens` folder into your `config/custom_components/` directory; the folder name must stay `git_ha_ppens`
3. **Restart** Home Assistant
4. Go to **Settings → Devices & Services → Add Integration** and search for **git-ha-ppens**

---

## 📑 Table of Contents

- [📥 Installation](#-installation)
- [✨ Features](#-features)
- [🔁 GitOps Workflow](#-gitops-workflow)
- [⚙️ Configuration](#️-configuration)
- [⏪ Roll back to a historical configuration](#-roll-back-to-a-historical-configuration)
- [🤖 AI Commit-Messages](#-ai-commit-messages)
- [🚀 Services](#-services)
- [📊 Sensors & Entities](#-sensors--entities)
- [⚡ Events](#-events)
- [💡 Example Automations](#-example-automations)
- [🛡️ Auto-Generated .gitignore](#️-auto-generated-gitignore)
- [🔧 Troubleshooting](#-troubleshooting)
- [🤝 Contributing](#-contributing)
- [📄 License](#-license)

---

## ✨ Features

### 🤖 Automatic Version Control
- 👁️ **File watcher** detects config changes in real time (powered by [watchdog](https://github.com/gorakhargosh/watchdog))
- ⏱️ **Configurable debounce interval** (default 5 min) to batch changes and avoid excessive commits
- 📝 **Auto-generated commit messages** listing the changed files

### 🔁 Auto-Sync (GitOps)
- 🔄 **Remote change detection** uses periodic fetch by default (5 min, configurable from 60–3600s) and supports signed GitHub push webhooks
- ⬇️ **Auto-pull** when the integration detects your instance is behind the remote
- ⬆️ **Auto-push** sends any clean local commits upstream, including commits created by ESPHome, VS Code, or manual Git commands
- ✅ **Pre-deploy check** *(optional)* — validates incoming remote changes after pulls or push-fallback merges and **automatically rolls them back** if the check fails

### 🔧 Manual Control
- **8 services** callable from automations, scripts, or Developer Tools:
  - `git_ha_ppens.commit` — create a commit with an optional custom message
  - `git_ha_ppens.push` — push commits to the configured remote
  - `git_ha_ppens.pull` — pull from remote (auto-backs up uncommitted changes first)
  - `git_ha_ppens.fetch` — fetch from remote without merging (updates ahead/behind counts)
  - `git_ha_ppens.sync` — commit + push in one step
  - `git_ha_ppens.diff` — get the current diff of uncommitted changes
  - `git_ha_ppens.discard_changes` — discard tracked local changes
  - `git_ha_ppens.gc` — safely clean up leftover Git data and optimize the repository
- **2 more services** while [SOPS encryption](#-secrets-encryption-with-sops-optional-options-menu-only) is enabled: `git_ha_ppens.encrypt_secrets` and `git_ha_ppens.decrypt_secrets`
- **Push, Pull, and Fetch buttons** when a remote is configured, plus an optional disabled-by-default **Discard Local Changes** button
- **Native rollback** from the configuration UI — select a historical commit, preview the changes, validate the configuration and restore it

### 🛡️ Security & Secrets
- 🚫 **Automatic `.gitignore`** for `secrets.yaml`, `.storage/`, databases, logs, and more
- 📦 **Core/Container backup protection** excludes HA-created `.tar` archives without hiding other files in a user-created `backups` directory
- 🔍 **Best-effort secret warning** checks staged or modified configuration files when the integration loads
- 🔔 Fires a `git_ha_ppens_secret_detected` event when potential secrets are found
- ⚠️ Secret warnings do not block commits or pushes and are not a substitute for a carefully maintained `.gitignore`
- 🪝 **Your own [Git hooks](#-git-hooks) run for every commit**, for example a `pre-commit` secret scanner; a rejected commit raises a repair
- ✍️ **Optional SSH commit signing** so GitHub or GitLab show commits as verified (off by default)
- 🔐 **Optional SOPS/age encryption** of secret files, so only encrypted copies are committed (off by default)

### ☁️ Remote Support
- Push and pull from **GitHub**, **GitLab**, **Bitbucket**, self-hosted servers such as **Gitea** or **Forgejo**, or any git remote
- **HTTPS** with personal access token or **SSH key** authentication; plain **HTTP** only for hosts in your local network
- New repositories use the **default branch of the remote**, for example `master`

### 📊 Visibility & Monitoring
- **12 sensors** + **1 binary sensor** for real-time git status and repository size, plus one of each for SOPS readiness while SOPS is enabled
- **Events** for commit, push, pull, fetch, garbage collection, errors, and secret detection
- 🧹 **Repository maintenance**: a repair warns about large leftover Git data, with optional scheduled `git gc`
- 🩹 **Home Assistant repairs** explain problems that need your attention, such as rejected credentials or pushes, and most of them clear themselves once solved (see the [overview](#-troubleshooting))
- Build dashboards, notifications, and automations around your config history

### 🩺 Diagnostics
- Full diagnostics support via **Settings → Devices & Services → git-ha-ppens → Diagnostics**
- Sensitive values are **automatically redacted**

---

## 🔁 GitOps Workflow

GitOps means your git repository is the **single source of truth** for your Home Assistant configuration. Instead of editing files directly on your HA instance, you manage changes through git — and your instance automatically stays in sync.

With git-ha-ppens you get a full GitOps loop without any extra tooling:

```
Edit config in VS Code / GitHub  →  push to remote
         ↓
git-ha-ppens fetches periodically (default: every 5 min)
         ↓
Detects your instance is behind  →  auto-pull
         ↓
(optional) Pre-deploy check  →  rollback if config is invalid
         ↓
Home Assistant is up to date ✓
```

### Why this matters

- **Edit from anywhere** — use your local editor, the GitHub web UI, or any other git client. Changes reach HA automatically.
- **Review before it goes live** — open a pull request for config changes and merge only when you're ready.
- **Instant rollback** — select a previous configuration directly in the Home Assistant UI. The integration restores it as a new commit without rewriting history or requiring Git commands.
- **Safe deploys** — enable the optional pre-deploy check to run a Home Assistant configuration check on incoming changes. If it fails, the remote merge is rolled back automatically and your instance keeps running on the last working config.
- **Full history** — every config change is a commit. Know exactly what changed, when, and why.

### Enabling the GitOps loop

1. Configure a remote repository (GitHub, GitLab, etc.) in the integration setup
2. Enable **Auto-Pull** in the commit settings
3. Set a **Fetch Interval** (default 5 min) so the integration checks for remote changes periodically
4. Optionally enable **Auto-Push** to send clean local commits upstream automatically, including commits created by external tools
5. Optionally enable the **Pre-deploy check** to validate incoming changes and roll back automatically if the config is broken

That's it. From this point on, your HA config and your git remote stay in sync automatically.

> 🛡️ **Pre-deploy check:** When enabled for the Home Assistant configuration directory, every incoming remote merge — whether triggered by a pull or by a rejected push that needs to integrate remote commits — runs a Home Assistant configuration check **after** merging and before the result is pushed. If the check reports errors, or if it cannot run with the fallback disabled, git-ha-ppens performs a `git reset --hard` back to the last working commit, fires a `git_ha_ppens_check_failed` event, and creates a persistent notification listing the errors — so a bad commit on the remote can't take down your instance. Repositories outside the Home Assistant configuration directory (for example, a separate ESPHome folder) continue to sync and skip this check.
>
> If a Home Assistant update breaks the checker, turn on **Allow merges if the checker is unavailable** in **Configure → General** to let remote merges proceed when the checker cannot run. Keep **Validate remote changes before applying** enabled so reported configuration errors still trigger rollback. The fallback is off by default and applies to remote merges. Snapshot restores for the Home Assistant configuration directory still require a successful check.
>
> Automatic pulls skip a rejected revision until the remote advances or the integration reloads. Saving the fallback setting reloads the integration so it can consider the same revision again. Once you push a corrective commit, Auto-Pull explicitly merges and validates the corrected history. If Auto-Push is also enabled, git-ha-ppens publishes that validated merge automatically so the repository returns to a fully synchronized state. A real content conflict is aborted cleanly and still requires manual resolution; remote history is never force-pushed.

---

## ⚙️ Configuration

The integration is configured entirely through the UI. The setup flow has **3 steps**:

### Step 1: 📁 Repository Settings

| Option | Description | Default |
|--------|-------------|---------|
| `repo_path` | Path to the HA configuration directory | `/config` |
| `git_user` | Git author name for commits | *(required)* |
| `git_email` | Git author email for commits | *(required)* |

### Step 2: 🔄 Auto-Commit Settings

| Option | Description | Default |
|--------|-------------|---------|
| `auto_commit` | Automatically commit when files change | `true` |
| `auto_push` | Push any clean local committed history to the remote, including commits created by external tools | `true` |
| `auto_pull` | Pull automatically when the instance is behind the remote | `false` |
| `pre_deploy_check` | Validate incoming remote merges and roll back on configuration errors | `false` |
| `pre_deploy_fail_open` | Allow incoming remote merges when enabled validation cannot run | `false` |
| `commit_interval` | Debounce interval in seconds (30–86400) | `300` |
| `scan_interval` | Refresh local Git status sensors such as branch, last commit, and uncommitted changes (10–3600 seconds) | `30` |
| `fetch_interval` | Seconds between automatic fetches when remote polling is enabled (60–3600) | `300` |
| `remote_polling` | Enable scheduled remote synchronization and startup branch discovery | `true` |

### Step 3: ☁️ Remote Repository *(recommended; required for GitOps sync)*

A remote repository is optional only if you want to use git-ha-ppens for local
version history, status monitoring, and configuration restores. Configure a
remote to use Push, Pull, Fetch, off-device backups, or the automatic GitOps
workflow. The `auto_push`, `auto_pull`, and `fetch_interval` settings only take
effect when a remote is configured.

| Option | Description | Default |
|--------|-------------|---------|
| `remote_url` | Git remote URL (HTTPS or SSH; plain HTTP for local network hosts) | *(empty)* |
| `auth_method` | `none` / `token` / `ssh` | `none` |
| `auth_token` | Personal access token (for HTTPS or local HTTP) | *(empty)* |
| `auth_username` | Username paired with the token | `oauth2` |
| `ssh_key_path` | Path to SSH private key file | *(empty)* |
| `webhook_secret` | Shared secret for GitHub push notifications, available during setup and in General options | *(empty)* |

#### GitHub push webhook

1. Open **Remote Repository and Webhook** during setup, or **Configure → General** for an existing entry. In **GitHub webhook**, copy the generated payload URL and set a unique secret (for example, generate one with `openssl rand -hex 32`). If the displayed URL is blank or local, set your Home Assistant external HTTPS URL in **Settings → System → Network**.
2. In the GitHub repository’s **Settings → Webhooks**, add a webhook. Paste the copied URL into **Payload URL**, choose `application/json`, enter the same secret, and select **Just the push event**. The Home Assistant endpoint must be reachable by GitHub.
3. Enable **Auto-pull** to apply incoming commits. Enable **Validate remote changes before applying** for the Home Assistant configuration repository to require a successful configuration check. In the **Remote polling** section, leave **Poll the remote repository** on to recover missed deliveries, or turn it off to fetch on webhooks.

The endpoint authenticates the raw payload using GitHub’s SHA-256 signature.
A signed push to the checked-out branch queues a fetch from the configured
origin. With auto-pull off, the fetch only updates remote tracking state and
status. The endpoint accepts payloads up to 1 MiB. A successful response
acknowledges receipt. Check the integration’s status and events for the result.
Clear the secret to disable the endpoint.

Turning off remote polling skips startup remote branch discovery and the initial
automatic push. Start with a checkout that tracks the intended branch, or
establish tracking with the manual Push action. Local status scans and pushes
from the integration’s auto-commit watcher still run. Manual Git operations and
pushes that reconcile divergent history may contact origin. Commits made
outside the watcher can be sent with manual Push.

The `oauth2` authentication username preserves existing GitHub and GitLab
setups. Bitbucket repository, project, or workspace access tokens commonly use
`x-token-auth`; Bitbucket API tokens can use `x-bitbucket-api-token-auth` or the
account's Bitbucket username. The setting is ignored for SSH and unauthenticated
remotes.

With remote polling enabled, a new repository uses the default branch of the
remote, for example `master`.
If the remote is empty or cannot be reached, it uses `main`. Configure the
remote during the initial setup: a repository that already has commits, for
example because the remote was only added later in the options, keeps its
current branch.

#### Self-hosted Git servers (Gitea, Forgejo, GitLab, …)

Self-hosted servers work like any other remote; host names and IP addresses
are both supported. Copy the clone URL your server shows for the repository:

| Setup | Example `remote_url` |
|-------|----------------------|
| HTTPS with token | `https://git.example.com/user/homeassistant.git` |
| SSH (default port) | `git@192.168.1.10:user/homeassistant.git` |
| SSH (custom port) | `ssh://git@192.168.1.10:2222/user/homeassistant.git` |
| Plain HTTP in the local network | `http://192.168.1.10:3000/user/homeassistant.git` |

Plain, unencrypted `http://` remotes are accepted only for hosts inside your
local network: private, loopback, link-local, and CGNAT/Tailscale
(`100.64.0.0/10`) IP addresses, `localhost`, single-label names such as a
Docker service name (`http://gitea:3000/…`), and names ending in `.local`,
`.lan`, `.home.arpa`, or `.internal`. Other hosts must use HTTPS or SSH, so a
token is never sent over the internet in plain text. Keep in mind that even in
the local network, HTTP transmits the token and your configuration
unencrypted; HTTPS (for example with a Let's Encrypt certificate obtained via
the DNS-01 challenge, which needs no public exposure) or SSH is preferable.

HTTPS remotes need a certificate that Git trusts. Self-signed certificates are
not supported; use SSH or HTTP in the local network for such servers instead.

### 🧹 Repository maintenance *(General Settings only)*

Interrupted Git operations (for example a Home Assistant restart while a large
file is being staged) can leave temporary files in `.git` that Git never
removes on its own. git-ha-ppens measures the Git directory every ten minutes
and raises a repair when more than 1 GiB of such leftover data has accumulated.

| Option | Description | Default |
|--------|-------------|---------|
| `auto_gc` | Periodically run a standard `git gc` | `false` |
| `auto_gc_interval_days` | Days between automatic garbage collection runs (1–30) | `7` |

Garbage collection always uses Git's standard, non-aggressive `git gc`. Only
leftovers and unreachable objects older than two weeks (Git's default
`gc.pruneExpire`) are removed, because newer files may still belong to a Git
operation that is running at the same time, for example from an editor add-on.
History is never rewritten. Scheduled runs skip a cycle while another
git-ha-ppens operation is active and never delay the status updates. The first
run on a large repository can take several minutes and use noticeable CPU.

### ✍️ Commit signing *(optional, Options menu only)*

git-ha-ppens can sign every commit it creates with an SSH key, so that GitHub
or GitLab show it as **Verified** and branch rules that require signed commits
are met. Signing is **off by default**: existing and new installations behave
exactly as before until you enable it.

Requirements: Git 2.34 or newer and `ssh-keygen` on the Home Assistant host.

1. Create a dedicated signing key **without a passphrase**. `.ssh/` is excluded
   by the default `.gitignore`:
   ```bash
   ssh-keygen -t ed25519 -N "" -C "git-ha-ppens signing" -f /config/.ssh/git_signing
   ```
2. Add the content of `/config/.ssh/git_signing.pub` to your Git host as a
   **signing key** (on GitHub: *Settings → SSH and GPG keys → New SSH key →
   Key type: Signing Key*). An authentication key alone is not enough.
3. Make sure the **Git email** in the git-ha-ppens settings is a verified email
   address of that account; otherwise the host shows the signature as
   unverified.
4. Open **Settings → Devices & Services → git-ha-ppens → Configure → Commit
   signing**, enable signing and enter the absolute path of the private key.
   git-ha-ppens checks the Git version, `ssh-keygen`, that a key inside the
   repository is ignored and not tracked, and signs a test message before it
   saves the setting.

Every commit git-ha-ppens creates is signed: automatic and manual commits,
backup commits before a pull, merge commits from pulls and pushes, and restore
commits. Commits pulled from the remote keep their original signatures.

If a commit cannot be signed (for example because the key was moved),
git-ha-ppens does **not** fall back to an unsigned commit. Your changes stay in
the working tree, the `git_ha_ppens_error` event fires as usual and a repair
explains the problem. It disappears after the next successfully signed commit.
To stop signing, disable it in the same menu.

### 🔐 Secrets encryption with SOPS *(optional, Options menu only)*

git-ha-ppens can encrypt secret files such as `secrets.yaml` with
[SOPS](https://github.com/getsops/sops) and an [age](https://age-encryption.org)
key before they are committed. Git then stores only an encrypted copy next to
each file (`secrets.yaml` → `secrets.enc.yaml`, `x.json` → `x.enc.json`), so
your secrets are backed up and versioned without being readable in the
repository. Encryption is **off by default**: installations that do not enable
it behave exactly as before.

Requirements: the `sops` program on the Home Assistant host, either on the
`PATH`, at a path you enter in the settings, or
[downloaded from the options](#-downloading-sops). Tested with sops **3.12.2**
and **3.13.3**; older versions are untested.

1. Open **Settings → Devices & Services → git-ha-ppens → Configure → Secrets
   encryption (SOPS)** and enable **Encrypt secrets with SOPS**.
2. Paste an existing key (`AGE-SECRET-KEY-1…`), for example when you set up
   Home Assistant again, or leave **Age secret key** empty. An empty field
   keeps the stored key; only if no key is stored yet and the repository holds
   no encrypted copies, a new key pair is generated. If it already holds
   encrypted copies, the key must be the one that decrypts them.
3. Optionally adjust **Secret files**: one path or glob pattern per line,
   relative to the repository and matched case-insensitively. The defaults are
   `secrets.yaml`, `**/secrets.yaml`, `*gcp*.json` and `*service_account*.json`.
4. Optionally enter the **Path to the sops program** if `sops` is not on the
   `PATH`. Encryption is not turned on while `sops` cannot be found; to
   download it first, see [Downloading sops](#-downloading-sops).
5. A generated key is shown **once**. Back it up (see below), then submit to
   turn encryption on. The integration reloads with the new settings.

Before encryption is turned on, every configured YAML or JSON secret file is
encrypted and decrypted once with a throwaway key. If a value would come back
different (see **Limitations** below), encryption stays off and the
form names the file, never the value, so you can fix it first.

If a secret file differs from its encrypted copy in the repository when you
turn encryption on, a confirmation step names it: the next commit would replace
the encrypted copy with the local file. Confirm only if the local files are
current. Otherwise encryption stays off; move those files out of the repository
and restore them as described in
[Back up the age key](#-back-up-the-age-key).

From then on, every commit git-ha-ppens creates first encrypts the changed
secret files and stages their encrypted copies, never the plaintext. Plaintext
secret files are never committed: a missing `.gitignore` rule for one is added, and a commit is
refused if a custom rule re-includes it. git-ha-ppens also adds
`!*.enc.yaml`, `!*.enc.yml` and `!*.enc.json` to `.gitignore` and creates a
`.sops.yaml` for your recipient if the repository has none. Pulls, restores and
the merge a push falls back to decrypt the encrypted copies they change and
write every secret file that is missing. A secret whose content did not change
is never encrypted again, even if its formatting differs from what `sops`
writes, so several instances can share one repository without conflicts.

If `sops` fails, git-ha-ppens raises the repair **Secrets could not be
encrypted or decrypted** with the reason; it disappears once encryption and
decryption work again:

- A secret file that cannot be **encrypted** (for example because a value would
  change, or the file was emptied) keeps its last encrypted copy. All other
  changes are still committed and pushed, so one bad value never stops your
  backups. Edits to that secret file are not backed up until it is fixed.
- If secrets pulled from the remote cannot be **decrypted**, typically because
  the key was changed on another instance, the pull is rolled back completely
  and automatic pulls pause until the remote changes again or you enter the
  new key. Your local files stay as they are.
- A `sops` run that does not finish within 120 seconds is stopped and reported
  instead of blocking all Git operations.

Entering a different key later re-encrypts the encrypted copies for it and
commits them. If the stored key cannot decrypt the encrypted copies, for
example because a wrong key was entered on a new instance, a key that decrypts
all of them replaces the stored key, whether encryption is on or off. The
replaced key's recipient is removed from `.sops.yaml` and from the encrypted
copies that list it.

Turning encryption off keeps the stored key and changes no files; the SOPS
services and sensors are removed until you turn it on again. While it is off,
edits to secret files are no longer backed up: the plaintext files stay
excluded by `.gitignore`, and their encrypted copies keep their old content.
Turning encryption on again asks before local files replace encrypted copies
that differ from them (see above).

#### 📦 Downloading sops

If `sops` is not installed, tick **Download sops instead of saving** at the
end of the SOPS settings and submit. Nothing else on that form is saved. A
separate confirmation names the version, the source and the size; only
ticking it there starts the download. Setup, status polling and the lookup of
the program never download anything.

| | What | Detail |
|:-:|:--|:--|
| 📌 | Version | sops **v3.13.3**, the official release from `github.com/getsops/sops` |
| 🖥️ | Platforms | Linux on **amd64** (52.1 MB) and **arm64** (48.3 MB); other systems need sops installed by hand |
| 🔒 | Verification | The SHA-256 checksum of each file is built into the integration and never fetched at runtime. A download that does not match is deleted |
| 📁 | Location | `.storage/git_ha_ppens/sops`, executable by the Home Assistant user only |

The program is looked up in this order: the configured **Path to the sops
program** (if set, nothing else is used), then `sops` on the `PATH`, then the
downloaded copy. The downloaded copy is used only while it still matches the
pinned checksum, is a regular file (not a link) owned by the Home Assistant
user, writable by no one else and executable; it is checked again whenever the
file changes. A copy that fails is ignored and the reason is logged once. A
copy from an older pinned version must be downloaded again. If the finished
download cannot be used, for example because `.storage` is mounted `noexec`,
the dialog reports an error instead of success.

> [!IMPORTANT]
> The dialog waits for the whole download and shows no progress. Behind a
> reverse proxy with a short timeout it can show an error although the
> download completes. Before downloading again, try turning encryption on:
> it is refused only while sops cannot be found.

> [!NOTE]
> The downloaded copy is about 50 MB and is part of Home Assistant backups,
> which include `.storage/`. A `.gitignore` next to it keeps it out of Git,
> even if you track `.storage/`.

#### 🔑 Back up the age key

Without the age secret key, the encrypted copies in your repository cannot be
decrypted, not even by you after a reinstall. Store the key in a
password manager or another safe place.

git-ha-ppens keeps the key in its config entry, that is in
`.storage/core.config_entries`, which Home Assistant backups include.
`.storage/` is excluded by the default `.gitignore`. Do not track it in Git.
While encryption is on, a file that holds the age key is not committed, and
unpushed commits that hold it are not pushed. This also covers replaced keys and
the keys of other recipients listed in `.sops.yaml`. Diffs, including those sent to an
AI agent, leave out plaintext secret files and redact age keys. None of this
applies while encryption is off, although the key stays stored.

> [!WARNING]
> On a new instance or a fresh clone, a fresh Home Assistant installation
> already has a placeholder `secrets.yaml`. It differs from the encrypted copy
> in the repository, so enabling SOPS asks whether it replaces that copy:
> leave the box unchecked, or the next commit encrypts the placeholder over
> your stored secrets. `decrypt_secrets` also refuses to overwrite it.

To restore your secrets on a new instance or a fresh clone:

1. Enable SOPS and enter the backed-up key in the SOPS settings. A key that
   cannot decrypt the encrypted copies is refused, and without a key no new one
   is generated while encrypted copies exist.
2. If the confirmation step names secret files (such as the placeholder
   `secrets.yaml`), leave the box unchecked, move those files out of the
   repository and enable SOPS again.
3. Secret files that do not exist yet are written from their encrypted copies
   right after the integration loads. You can also call
   `git_ha_ppens.decrypt_secrets`, and a pull, restore or push merge that
   applies changes writes missing secret files as well. Existing files are
   never overwritten this way.

#### 🩹 Plaintext secrets already tracked by Git

If Git already tracks one of the configured secret files in plaintext (for
example from before encryption was enabled), git-ha-ppens commits and pulls
nothing and raises the repair **Plaintext secrets are tracked by Git**.
Submitting it removes these files from the Git index and commits all pending
changes together with their encrypted copies. The files stay on disk. The old
values remain in the Git history, so change those secrets wherever they are
used. Other clones delete these files at their next pull unless they also run
git-ha-ppens with SOPS enabled, so back them up there first.

#### ⚠️ Limitations

- Editing only a secret file is not seen by the file watcher, because the
  plaintext file is ignored by Git. The periodic check (every commit interval)
  notices it and commits the encrypted copy; any earlier commit includes it
  too.
- If a secret is saved while a pull, push merge or restore is also changing
  it, the operation fails and is rolled back, and the saved content is kept.
  After a pull or push merge, the next sync then reports a conflict on the
  encrypted copy, which you resolve with Git by hand. This also happens when
  the remote only re-encrypted the same value.
- Changing the key does not rewrite history: earlier commits stay readable only
  with the old key, so keep the old key as long as you need that history.
- If a secret file and its encrypted copy both changed since they were last in
  sync, for example after a `git pull` outside Home Assistant followed by a
  local edit, nothing is overwritten. Delete the one you do not want to keep
  and commit again.
- A secret file is refused if decrypting its encrypted copy would not give the
  same values: unquoted dates, times, very large numbers, words such as `yes`
  or `off`, numbers such as `400.0`, and tags such as `!include` or
  `!env_var`. It is also refused if any value would stay unencrypted, because
  of `.sops.yaml` rules or a key ending in `_unencrypted`. A refused file keeps
  its last encrypted copy and raises the repair described above; other changes
  are still committed. An emptied YAML secret file is refused the same way.
- If two instances turn on SOPS independently before either has pulled the
  other's encrypted copy, Git reports a conflict on that encrypted copy and the
  push or pull is rolled back; the error names the file. Turn SOPS on for one
  instance first, push, and let the others pull before enabling it there.
- Restoring a commit from before a key change needs the old key, so the
  restore fails and is rolled back while only the new key is stored.
- The key is stored in the config entry (see above).
- `sops` runs with an empty home directory and ignores age keys found on the
  host; the configured key is the only age key it uses. If your `.sops.yaml`
  lists additional PGP or KMS recipients, `sops` does not find their keyrings or
  credentials in your home directory. Provide them through environment variables
  of the Home Assistant process, such as `GNUPGHOME` or
  `AWS_SHARED_CREDENTIALS_FILE`.
- When git-ha-ppens rewrites an existing `.sops.yaml` (to add your recipient or
  change the key), comments in it are lost.
- On a new instance, secret files that differ from their encrypted copies
  must be moved away and restored with `git_ha_ppens.decrypt_secrets` (see
  above).
- While SOPS is off, edits to secret files are not backed up.
- Repositories where `.git` is a file instead of a directory (Git worktrees and
  submodules) are not supported.
- Decrypting writes the file the way `sops` formats it, so blank lines and
  quoting can change. An existing file keeps its permissions; a new one is
  readable by the Home Assistant user only.

### 🪝 Git hooks

git-ha-ppens commits with the regular `git` command and never skips hooks, so
the hooks of your repository (in `.git/hooks/` or the directory set in
`core.hooksPath`) run for every commit it creates: automatic and manual
commits, backup commits before a pull and restore commits. Merges during a pull
or push run `pre-merge-commit`, and pushes run `pre-push`. git-ha-ppens installs
no hooks itself, and repositories without hooks are not affected.

A hook can therefore keep things out of your repository, for example
[detect-secrets](https://github.com/Yelp/detect-secrets) run by the
[pre-commit](https://pre-commit.com) framework:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/Yelp/detect-secrets
    rev: v1.5.0
    hooks:
      - id: detect-secrets
        args: ["--baseline", ".secrets.baseline"]
        # Encrypted SOPS copies are ciphertext, not leaked secrets
        exclude: '\.enc\.(yaml|yml|json)$'
```

If a hook rejects a commit, nothing is committed: the changes stay in the
working tree, the `git_ha_ppens_error` event fires as usual and the repair
**A Git hook rejected a commit** shows the hook and its output. It disappears
after the next successful commit. A hook that rejects a pull merge or a push
makes that pull or push fail with the hook's output.

Hooks run **inside Home Assistant**, not where you installed them:

- Every tool a hook calls must be available to Home Assistant itself. A hook
  installed with `pre-commit install` in the Studio Code Server or
  Terminal & SSH add-on points to that add-on's Python, so in Home Assistant
  every commit fails with "`pre-commit` not found" until you remove the hook
  from `.git/hooks/` or make the tool available.
- On Home Assistant OS, nothing can be installed permanently next to Home
  Assistant: the container is replaced with every update. A self-contained
  shell script works there; tools such as `pre-commit` are realistic with Home
  Assistant Container or Core, where you control the image or the Python
  environment.
- `pre-commit` downloads its hook environments to `~/.cache/pre-commit` on the
  first run, which needs internet access and takes a while. Point
  `PRE_COMMIT_HOME` of the Home Assistant process to a persistent directory
  such as `/config/.cache/pre-commit`; `.cache/` is excluded by the default
  `.gitignore`.
- Hooks must be quick and must not ask for input: git-ha-ppens waits for them,
  and its other Git operations wait as well.
- The hook's output appears in the repair, the error event and the log, so a
  hook should never print secret values. detect-secrets only prints the file,
  line and type of a finding.

> 💡 **Tip:** All settings can be changed later via **Settings → Devices & Services → git-ha-ppens → Configure**. The options menu provides **General Settings**, **Edit .gitignore**, **Restore configuration**, **Commit signing**, and **Secrets encryption (SOPS)**.

---

## ⏪ Roll back to a historical configuration

You can safely restore an earlier configuration without leaving Home Assistant
or using Git commands:

1. Open **Settings → Devices & Services → git-ha-ppens → Configure → Restore
   configuration**.
2. Choose one of the 20 most recent earlier commits. For an older state, select
   **Enter an older commit SHA** and enter its ID.
3. Review the selected commit, the newer commits that will be undone, the
   affected tracked files, and the diff statistics.
4. Confirm the restore and, when a remote is configured, choose whether to push
   the new restore commit immediately.

The current `HEAD` is shown above the recent-commit selector as active and
cannot be selected. To undo only the latest commit, select the first earlier
commit directly below it. The selected commit represents the exact tracked
configuration snapshot that will be restored.

The working tree must be completely clean, including staged, unstaged, and
untracked files. This prevents an unrelated local edit from being lost or
included in the restore. Ignored files and other files not tracked by Git are
not part of the snapshot and remain untouched.

After explicit confirmation, the integration restores the tracked tree from
the selected commit and runs a Home Assistant configuration check when the
repository is the live HA configuration directory. A failed check or Git
operation restores the original `HEAD`, index, and working tree. On success, a
new commit such as `revert: restore configuration to abc1234` is created and
verified to exactly match the selected historical snapshot.

This is an additive, history-preserving rollback. It does **not** reset or
rewrite branch history, and it never force-pushes. The default for pushing the
new restore commit follows the Auto-Push setting. If the push fails, the valid
restore commit remains local and can be sent later with the Push button.

---

## 🤖 AI Commit-Messages

By default, **git-ha-ppens** generates simple commit messages listing the changed files — for example `Auto: config.yaml changed` or `Auto: 3 files changed`. This works great out of the box and **does not require any AI setup**.

If you want more descriptive, context-aware commit messages, you can optionally enable **AI-generated commit messages**. The integration uses Home Assistant's built-in [Conversation](https://www.home-assistant.io/integrations/conversation/) service to analyze the git diff and generate a meaningful commit message — powered by whichever AI agent you have configured in HA (OpenAI, Google Generative AI, Ollama, etc.).

### ✅ Enabling AI Commit-Messages

Enable **Use AI for commit messages** and choose a **Conversation agent for AI commits** in **Auto-Commit Settings** during setup, or in **Configure → General → Local Git** afterward. The picker lists agents already configured in Home Assistant.

| Option | Description | Default |
|--------|-------------|---------|
| `ai_commit_messages` | Enable AI-generated commit messages | `false` |
| `ai_agent_id` | Conversation agent to use | *(empty)* |

> 💡 **Tip:** Leave `ai_agent_id` empty to use Home Assistant's default conversation agent. If you have multiple AI agents configured, you can specify exactly which one should generate your commit messages.

### 🔎 Diff Selection & Privacy

Before calling the conversation agent, git-ha-ppens builds a compact, bounded
view of the changes and distributes the available context across changed files.
The full output returned by `git_ha_ppens.diff` is not affected.

Common passwords, API keys, access and refresh tokens, authorization headers,
credential-bearing URLs, and private keys are redacted on a best-effort basis
before the prompt is sent. Redaction is an additional safeguard, not a
guarantee. Continue to exclude sensitive files such as `secrets.yaml` and
`.storage/` with `.gitignore`, especially when using a cloud-hosted conversation
agent.

### 🛡️ Fallback Behavior

AI commit messages are designed to **never interfere** with normal operation:

- 🔒 If AI is **disabled** (default), the integration works exactly as before — no AI code is executed at all
- ⚠️ If AI is **enabled** but the conversation agent is **unavailable** or returns an error, the integration silently falls back to the standard auto-generated message
- ✅ **Commits are never blocked** by AI failures — your configuration changes are always saved regardless of AI availability

> 📌 **No AI? No problem.** The integration is fully functional without any AI agent configured. The AI feature is a purely optional enhancement.

---

## 🚀 Services

The git-ha-ppens device page provides an optional **Discard Local Changes**
button. When a remote repository is configured, it also provides **Push**,
**Pull**, and **Fetch** buttons under **Controls**. The Push button first commits
all pending changes using the configured standard or AI commit-message
behavior, then immediately pushes them to the remote. Pull and Fetch run the
same operations as the corresponding services below.

The destructive **Discard Local Changes** button is disabled by default and
must be enabled from its entity settings. It restores staged and unstaged
changes to tracked files back to `HEAD`. Untracked files are preserved. This is
not a historical rollback, does not reset to the remote branch, and cannot undo
a change after auto-commit has already created a commit.

| Service | Description | Parameters |
|---------|-------------|------------|
| `git_ha_ppens.commit` | Stage all changes and create a commit | `message` *(optional)* — custom commit message |
| `git_ha_ppens.push` | Push commits to the configured remote | — |
| `git_ha_ppens.pull` | Pull from remote (backs up uncommitted changes first) | — |
| `git_ha_ppens.fetch` | Fetch from remote without merging — updates the ahead/behind counts | — |
| `git_ha_ppens.discard_changes` | Permanently discard staged and unstaged changes to tracked files; untracked files are preserved | — |
| `git_ha_ppens.sync` | Commit + push in one step | `message` *(optional)* — custom commit message |
| `git_ha_ppens.diff` | Get the current diff of uncommitted changes | — *(returns response data)* |
| `git_ha_ppens.gc` | Run a standard `git gc`: remove leftover Git data older than two weeks and optimize the repository without rewriting history | — |
| `git_ha_ppens.encrypt_secrets` | *SOPS only.* Encrypt secret files to their encrypted copies; nothing is staged or committed | `files` *(optional)* — secret files relative to the repository; empty means all configured files |
| `git_ha_ppens.decrypt_secrets` | *SOPS only.* Write secret files from their encrypted copies. Refuses, naming the file and writing nothing, if a secret file holds changes that are not encrypted yet; move such a file away to restore it from its encrypted copy | `files` *(optional)* — secret files relative to the repository; empty means all configured files |

The two SOPS services exist only while an entry has
[SOPS encryption](#-secrets-encryption-with-sops-optional-options-menu-only)
enabled. They act on the first loaded entry with SOPS enabled. They accept
only files that match the configured secret files and lie inside the
repository, and they wait for any running Git operation.

### Example: Call sync from an automation

```yaml
action:
  - service: git_ha_ppens.sync
    data:
      message: "Manual sync from automation"
```

### Example: Get the current diff

The `diff` service returns response data containing the diff content and a status summary. Use it in scripts or automations to inspect changes before committing.

```yaml
action:
  - service: git_ha_ppens.diff
    response_variable: git_diff
```

---

## 📊 Sensors & Entities

### Sensors

| Entity | Description | Attributes |
|--------|-------------|------------|
| `sensor.git_ha_ppens_last_commit` | Last commit hash (short) | `message`, `author`, `full_hash` |
| `sensor.git_ha_ppens_last_commit_time` | Timestamp of last commit | — |
| `sensor.git_ha_ppens_uncommitted_changes` | Number of changed files | `changed_files`, `untracked_files`, `staged_files` |
| `sensor.git_ha_ppens_branch` | Current branch name | — |
| `sensor.git_ha_ppens_remote_status` | Sync status (e.g. "in sync", "ahead 3") | `ahead`, `behind`, `remote_configured`, `has_upstream`, `total_commits` |
| `sensor.git_ha_ppens_commits_ahead` | Number of local commits not yet pushed | — |
| `sensor.git_ha_ppens_commits_behind` | Number of remote commits not yet pulled | — |
| `sensor.git_ha_ppens_last_fetch_time` | Timestamp of last successful fetch | — |
| `sensor.git_ha_ppens_last_pull_time` | Timestamp of last successful pull | — |
| `sensor.git_ha_ppens_last_push_time` | Timestamp of last successful push | — |
| `sensor.git_ha_ppens_repo_size` | Total size of the `.git` directory *(diagnostic, refreshed every 10 minutes)* | `pack_size`, `pack_count`, `loose_size`, `loose_object_count` |
| `sensor.git_ha_ppens_garbage_size` | Size of leftover temporary Git files *(diagnostic, refreshed every 10 minutes)* | `garbage_file_count`, `last_gc_time`, `auto_gc` |
| `sensor.git_ha_ppens_sops_status` | *SOPS only.* `ready` (the `sops` program and an age key are present; `sops` is not run for this check), `sops_not_found` or `key_missing`; unknown if the check fails *(diagnostic, refreshed with every status poll)* | — |

### Binary Sensors

| Entity | Description | Device Class |
|--------|-------------|--------------|
| `binary_sensor.git_ha_ppens_dirty` | `on` when there are uncommitted changes | `problem` |
| `binary_sensor.git_ha_ppens_sops_ready` | *SOPS only.* `on` when the `sops` program and an age key are present; unknown if the check fails *(diagnostic)* | — |

The SOPS entities exist only while SOPS encryption is enabled; turning it off
removes them.

---

## ⚡ Events

Use these events as automation triggers to build notifications, dashboards, or recovery workflows.

| Event | Fired when | Data |
|-------|-----------|------|
| `git_ha_ppens_commit` | A commit is created | `hash`, `message`, `author`, `changed_files`, `auto` |
| `git_ha_ppens_push` | Commits are pushed | `commits_pushed`, `auto` *(not sent by the `push` and `sync` actions)* |
| `git_ha_ppens_pull` | Commits are pulled | `commits_pulled`, `changed_files`, `auto` |
| `git_ha_ppens_fetch` | A fetch completes | `auto` |
| `git_ha_ppens_check_failed` | A pull or historical restore was blocked and rolled back by the configuration check | `errors`, `auto` |
| `git_ha_ppens_restore` | A historical snapshot was restored as a new commit | `target_hash`, `target_message`, `restore_hash`, `commits_restored`, `changed_files`, `pushed`, `auto` |
| `git_ha_ppens_gc` | A garbage collection finished | `git_dir_size_before`, `git_dir_size_after`, `garbage_size_before`, `garbage_size_after`, `freed_bytes` *(all in bytes)*, `auto` |
| `git_ha_ppens_error` | A git operation fails | `operation`, `error` |
| `git_ha_ppens_secret_detected` | Potential secrets are found in staged or modified files during the load-time scan | `findings`, `count` |
| `git_ha_ppens_sops_encrypted` | `git_ha_ppens.encrypt_secrets` wrote encrypted copies | `files` *(encrypted copies written)* |
| `git_ha_ppens_sops_decrypted` | `git_ha_ppens.decrypt_secrets` wrote secret files | `files` *(secret files written)* |
| `git_ha_ppens_sops_error` | One of the two SOPS services failed | `operation` (`encrypt` or `decrypt`), `files` |

---

## 💡 Example Automations

### 🔔 Notify when your instance is behind the remote

A useful GitOps signal: let HA notify you when new commits are available on the remote but haven't been pulled yet (e.g. if auto-pull is disabled).

```yaml
automation:
  - alias: "Git: Notify when behind remote"
    trigger:
      - platform: numeric_state
        entity_id: sensor.git_ha_ppens_commits_behind
        above: 0
    action:
      - service: notify.mobile_app
        data:
          title: "git-ha-ppens"
          message: "{{ states('sensor.git_ha_ppens_commits_behind') }} new commit(s) available on the remote."
```

### ❗ Notify when a Git operation fails

```yaml
automation:
  - alias: "Git: Operation failed"
    trigger:
      - platform: event
        event_type: git_ha_ppens_error
    action:
      - service: notify.mobile_app
        data:
          title: "git-ha-ppens: {{ trigger.event.data.operation }} failed"
          message: "{{ trigger.event.data.error }}"
```

### 🔔 Notify when changes are uncommitted for over an hour

```yaml
automation:
  - alias: "Git: Remind to commit"
    trigger:
      - platform: state
        entity_id: binary_sensor.git_ha_ppens_dirty
        to: "on"
        for: "01:00:00"
    action:
      - service: notify.mobile_app
        data:
          title: "git-ha-ppens"
          message: "You have uncommitted configuration changes."
```

### 📅 Weekly configuration snapshot

```yaml
automation:
  - alias: "Git: Weekly snapshot"
    trigger:
      - platform: time
        at: "02:00:00"
    condition:
      - condition: time
        weekday:
          - sun
    action:
      - service: git_ha_ppens.commit
        data:
          message: "Weekly config snapshot"
```

### 🚨 Alert on secret detection

```yaml
automation:
  - alias: "Git: Secret detected alert"
    trigger:
      - platform: event
        event_type: git_ha_ppens_secret_detected
    action:
      - service: notify.mobile_app
        data:
          title: "⚠️ git-ha-ppens Security Alert"
          message: "Found {{ trigger.event.data.count }} potential secret(s) in staged or modified files!"
```

### 🛡️ Alert when remote changes are blocked by the pre-deploy check

```yaml
automation:
  - alias: "Git: Pre-deploy check blocked remote changes"
    trigger:
      - platform: event
        event_type: git_ha_ppens_check_failed
    action:
      - service: notify.mobile_app
        data:
          title: "🛡️ git-ha-ppens: Remote changes blocked"
          message: >-
            Config check failed, rolled back to the last working state:
            {{ trigger.event.data.errors | join(', ') }}
```

---

## 🛡️ Auto-Generated .gitignore

The integration automatically creates a `.gitignore` with sensible defaults for Home Assistant on first setup.

You can customize the `.gitignore` entries at any time via **Settings → Devices & Services → git-ha-ppens → Configure → Edit .gitignore**. The built-in editor lets you add, remove, or modify entries directly from the UI.

Only tracked files that are not ignored become part of commits, remote backups,
or historical restores. Home Assistant's UI-managed `.storage` directory is
excluded by default because it can contain credentials and internal state in
addition to dashboard configuration.

| Category | Entries |
|----------|---------|
| **Sensitive files** | `secrets.yaml`, `.storage/`, `.cloud/`, `tls/`, `.ssh/`, `.jwt_secret`, `SERVICE_ACCOUNT.json` |
| **HA Core/Container backups** | `backups/*.tar`, `tmp_backups/*.tar` *(only for the live HA config repository on installations without Supervisor)* |
| **Databases & logs** | `*.db`, `*.db-shm`, `*.db-wal`, `*.log`, `home-assistant_v2.db`, `home-assistant.log*`, `zigbee.db`, `OZW_Log.txt` |
| **System files** | `.HA_VERSION`, `known_devices.yaml`, `ip_bans.yaml` |
| **Python cache** | `__pycache__/`, `*.pyc`, `*.pyo` |
| **Runtime & other** | `.git/`, `deps/`, `tts/`, `.venv/`, `.cache/`, `.claude/`, `custom_components/`, `www/snapshots/`, `.ha_run.lock`, `.exports`, `.timeline`, `.vacuum` |
| **Zigbee2MQTT** | `zigbee2mqtt/state.json`, `zigbee2mqtt/coordinator_backup.json` |
| **Editor swap files** | `*.swp`, `*.swo` |

> 📌 Defaults are applied once during initial setup. After that, you can freely edit `.gitignore` — your changes will be preserved across restarts.

Home Assistant Core and Container installations store locally created backup
archives below the configuration directory. These compressed `.tar` files can
contain the complete configuration and, depending on the backup, the database;
they are large, binary, and potentially highly sensitive. When the configured
repository is the live Home Assistant configuration directory and no Supervisor
is present, git-ha-ppens therefore adds the precise root-relative patterns
`backups/*.tar` and `tmp_backups/*.tar`. Home Assistant OS/Supervised uses its
separate Supervisor backup storage, and repositories outside the live config
directory are not changed. Files such as `backups/notes.yaml`, nested files, and
similarly named directories elsewhere remain trackable.

Existing installations receive the same protection through a versioned
one-time migration. A git-ha-ppens-managed `.gitignore` is extended only when
Git confirms that its existing rules do not already cover the archives. Matching
archives that were already tracked are removed only from the Git index; the
files on disk and unrelated staged, unstaged, or untracked changes are preserved.
For a manually managed `.gitignore`, git-ha-ppens never adds rules: it logs a
warning that names any missing pattern and points to **Configure → Edit
.gitignore**.

> ⚠️ Removing an archive from the index affects future commits only. It does
> not remove data from existing local or remote Git history. If a backup archive
> was already pushed, inspect the repository history and assume credentials in
> the archive may have been exposed. Rotate affected credentials and clean the
> history using an appropriate manual process if necessary. git-ha-ppens never
> rewrites history or force-pushes this migration.

---

## 🔧 Troubleshooting

Start with **Settings → Devices & Services → git-ha-ppens → Diagnostics**
and the Home Assistant logs. Diagnostics redact configured credentials and make
it easier to identify repository, permission, and remote-status problems.

### 🩹 Repairs

Many problems that need your attention appear as a repair under **Settings →
System → Repairs**. Each repair names the cause and the next steps. Most of
them disappear on their own once the problem is solved.

| Repair | Raised when | What to do |
|--------|-------------|------------|
| **Git remote rejected the credentials** | Fetch, pull, or push fails because the token or SSH key is rejected | Token setups can enter and verify a new token directly in the repair. It clears after the next successful synchronization |
| **The Git remote rejected the push** *(also more specific variants for GitHub email privacy, protected branches, files that are too large, and diverged history)* | The remote refuses a push | Follow the steps in the repair. It clears after the next successful push |
| **Automatic commits are blocked by a Git index lock** | A `.git/index.lock` cannot be removed safely | Make sure no Git process is running, then remove the exact lock path shown in the repair. It clears after the next successful check |
| **Git operations are blocked by an embedded repository** | A nested Git repository or Gitlink was found | See [ESPHome or another app created an embedded Git repository](#troubleshooting-embedded-repository) below |
| **Git repository contains large leftover data** | More than 1 GiB of leftover temporary Git files has accumulated | See [The `.git` directory is much larger than expected](#troubleshooting-large-git-directory) below |
| **Commits cannot be signed** | Commit signing is enabled, but a commit cannot be signed | Check the key and its path under **Configure → Commit signing**. It clears after the next signed commit |
| **A Git hook rejected a commit** | One of your own [Git hooks](#-git-hooks) rejects a commit | See [A Git hook rejected a commit](#troubleshooting-git-hook) below |
| **Plaintext secrets are tracked by Git** | SOPS is enabled, but Git tracks a secret file in plaintext | Submit the repair, see [Plaintext secrets already tracked by Git](#-plaintext-secrets-already-tracked-by-git) |
| **Secrets could not be encrypted or decrypted** | `sops` fails while SOPS is enabled | See [Secrets encryption with SOPS](#-secrets-encryption-with-sops-optional-options-menu-only). It clears once encryption and decryption work again |

### ❓ Common problems

<details>
<summary><strong>❌ "Git is not installed"</strong></summary>

The Home Assistant Core image used by Home Assistant OS and the official Home
Assistant Container image already include Git. If setup still reports this
error, restart Home Assistant and install any pending Core update. For a custom
container image, install Git in that image during its build.

If your prompt starts with `[core-ssh ~]`, you are inside the separate
**Terminal & SSH** add-on. Git in that terminal is independent of Home
Assistant Core: having or installing Git there does **not** make it available
to git-ha-ppens, because the integration runs inside the Home Assistant Core
container.

If the error occurs with an up-to-date official Home Assistant image, include
your Home Assistant version and diagnostics when reporting the problem.
</details>

<details>
<summary><strong>❌ Nothing is pushed / remote status is "no remote" or "not pushed"</strong></summary>

- Confirm that a remote URL is configured under **Configure → General Settings**
- Enable **Auto-Push** if clean local commits should be sent automatically. This also includes commits created by ESPHome, VS Code, or manual Git commands; no additional git-ha-ppens commit is required
- Press the **Push** button to commit pending changes and push them manually
- Check the Home Assistant logs if the remote was configured but could not be verified
- A completely empty remote is the simplest first-time setup. If the remote already has history, compatible histories are merged automatically; conflicts fail safely and are never resolved by force-pushing over remote commits
- When the remote rejects a push (for example GitHub email privacy, a protected branch, an oversized file, or a diverged history that cannot be merged automatically), git-ha-ppens raises a repair under **Settings → System → Repairs** with the remote response and the steps to resolve it. It disappears automatically after the next successful push
</details>

<details>
<summary><strong>❌ Push, pull, or fetch fails with "permission denied", "401", or "403"</strong></summary>

- When the remote rejects the credentials, git-ha-ppens raises a repair under **Settings → System → Repairs**. For token authentication you can enter and verify a new token directly in that repair; it disappears automatically after the next successful synchronization
- Check that the remote URL is correct and the repository exists
- Ensure the token or access key can read and write repository contents
- For GitHub classic tokens, this normally means the `repo` scope; fine-grained tokens must have access to the target repository and Contents read/write permission
- Verify the token authentication username for your provider: `oauth2` for existing GitHub/GitLab setups, commonly `x-token-auth` for Bitbucket repository access tokens, or the value required by your provider
- For SSH, ensure the private-key path is accessible from Home Assistant Core and the public key is registered with the provider
</details>

<details>
<summary><strong>❌ Auto-pull is not happening</strong></summary>

- **Auto-Pull** is disabled by default and requires a configured remote
- Press **Fetch** and check the `commits_behind` and `last_fetch_time` sensors
- Confirm that the incoming commits are on the tracked branch
- If the pre-deploy check blocked the pull, review the persistent notification, fix the remote configuration, and push a new commit. The same failing revision is skipped; the new revision is merged and validated automatically. With Auto-Push enabled, the recovered merge is also pushed back to the remote
- If Git reports a real merge conflict, git-ha-ppens aborts the merge without changing either branch. The error names the conflicting files. Resolve the conflicting changes manually, then use **Pull** or **Push** again
- Check **Settings → System → Repairs**: rejected credentials, an embedded repository, plaintext secrets tracked by Git, or secrets that could not be decrypted also stop automatic pulls until they are resolved
</details>

<details>
<summary><strong>❌ The branch is <code>main</code>, but the remote uses <code>master</code></strong></summary>

Push, pull, and fetch always use the branch that is currently checked out.
When git-ha-ppens creates a new repository, it asks the remote for its default
branch and uses it. If the remote is empty or cannot be reached, it uses
`main`.

A repository that already has commits is never moved to another branch. This
affects installations set up before version 1.5.2 and setups where the remote
was only added later in the options, because the first commit already exists
on `main` by then. git-ha-ppens then pushes to a separate `main` branch next to
the remote's `master`.

The easiest fix is to make `main` the default branch on your Git server. To
use `master` instead, switch the local repository to it manually with Git while
**Auto-Commit** and **Auto-Pull** are turned off.
</details>

<a id="troubleshooting-embedded-repository"></a>
<details>
<summary><strong>❌ ESPHome or another app created an embedded Git repository</strong></summary>

[ESPHome Device Builder](https://github.com/esphome/device-builder#version-history)
runs separately, but it can write to the shared `/config` directory. Its
version history adopts an existing parent Git repository. If ESPHome starts
before `/config/.git` exists, however, it can create `/config/esphome/.git`.
Git may then record `esphome` as a Gitlink instead of backing up the YAML files
themselves.

git-ha-ppens detects nested `.git` directories, `.git` files, and indexed
Gitlinks before changing repository contents or history. It blocks setup and
runtime mutations with a Home Assistant repair. This setup error is an
intentional safety stop, not a crash: open **Settings → System → Repairs**.

The repair offers a reversible **Migrate the ESPHome repository** action only
when it can prove that exactly `/config/esphome/.git` is a simple Device
Builder-managed repository. It refuses repositories with remotes, submodules,
extra worktrees, active Git operations or locks, ignored `esphome/` paths,
missing ignore rules for known secrets and Device Builder runtime state,
unexpected index entries, or ambiguous ownership. Before confirming the
migration, make sure ESPHome cannot write version-history data:

1. Open the ESPHome Device Builder Web UI. On Home Assistant OS or Supervised,
   go to **Settings → Apps → ESPHome Device Builder** and select
   **Open Web UI**.
2. Open the menu in the top-right corner and select **Settings**.
3. Under **Appearance**, enable **Expert Mode**, then turn off
   **Save version history**.

If that setting is unavailable, or if you prefer not to change it, stop the
ESPHome add-on or Device Builder instead. The repair then:

1. moves the inner `.git` directory atomically into a private
   `.git/git-ha-ppens-recovery/...` directory instead of deleting it;
2. prepares the real ESPHome files in a separate temporary Git index;
3. rejects Gitlinks, secrets, `.esphome/`, key files, and pairing files;
4. publishes the prepared index only if the real outer index is unchanged.

The success screen shows the recovery path. Keep that directory until you
have verified the ESPHome YAML files in the remote repository. With Auto-Commit
enabled, the staged snapshot is committed normally; otherwise use **Commit**
or **Sync**. The inner commit history is retained in the recovery copy but is
not merged into the outer history. Restart ESPHome if you stopped it. You may
also turn **Save version history** back on if you want ESPHome to create a
commit whenever a configuration is saved. It should then use `/config` as its
Git work tree instead of creating `/config/esphome/.git`. Confirm this with:

```bash
git -C /config/esphome rev-parse --show-toplevel
```

The expected output is `/config`. The ESPHome log may alternatively report
`Version history active (git work tree: /config)`.

If automatic migration is unavailable, use the repair's manual recheck after
the following procedure. The
[official Terminal & SSH add-on](https://github.com/home-assistant/addons/blob/master/ssh/config.yaml)
mounts `/backup` writable, which makes it a suitable recovery location:

```bash
git -C /config rev-parse --show-toplevel
git -C /config/esphome rev-parse --show-toplevel
git -C /config/esphome status --short
git -C /config/esphome log --oneline -n 10
git -C /config ls-files --stage -- esphome
```

First make sure ESPHome cannot write version-history data. In the ESPHome
Device Builder Web UI, open the top-right menu, select **Settings**, enable
**Expert Mode** under **Appearance**, and turn off **Save version history**.
Alternatively, stop ESPHome. Then preserve the inner repository outside
`/config`:

```bash
esphome_backup="/backup/esphome-git-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$esphome_backup"
mv /config/esphome/.git "$esphome_backup/dot-git"
```

Only when the first check showed mode `160000` for `esphome`, remove that
Gitlink from the outer index:

```bash
git -C /config rm --cached -f -- esphome
```

Before staging, verify that sensitive and runtime paths are ignored:

```bash
git -C /config check-ignore -v --no-index -- \
  esphome/secrets.yaml \
  esphome/.esphome/ \
  esphome/.device-builder.json \
  esphome/.device-builder-peer-link-key.bin \
  esphome/.receiver_peers.json \
  esphome/.offloader_pairings.json
```

Add missing ignore rules first. Then stage and inspect only the ESPHome path:

```bash
git -C /config add -A -- esphome
git -C /config status --short -- esphome
git -C /config ls-files --stage -- esphome
```

YAML files should have mode `100644`; no `160000`, `secrets.yaml`, `.esphome/`,
key, or pairing files may appear. Commit the verified path, reload
git-ha-ppens, restart ESPHome, and confirm that ESPHome now resolves the parent
work tree:

```bash
git -C /config commit -m "fix: track ESPHome configuration in main repository" -- esphome
git -C /config/esphome rev-parse --show-toplevel
```

The expected final output is `/config`. If it is `/config/esphome` again,
`esphome/` is usually ignored by the outer repository. Keep the recovery copy
until the remote backup has been verified. Once `/config` is confirmed, you
may turn **Save version history** back on if you want ESPHome to create its own
per-save commits in the shared repository.

Repositories excluded by the outer `.gitignore` do not block git-ha-ppens.
Correctly declared Git submodules are also allowed for compatibility, but
git-ha-ppens does not commit, pull, push, or otherwise manage their contents
recursively.
</details>

<details>
<summary><strong>❌ Auto-commit is not triggering</strong></summary>

- Verify `auto_commit` is enabled in the integration options
- The commit interval is a debounce: it starts after the most recent file change
- Check the current `.gitignore`; the watcher reloads it automatically, while `.git` itself is always ignored
- Review HA logs for file watcher errors
- If a Git operation was interrupted, git-ha-ppens automatically removes a regular `.git/index.lock` after it has been stale for at least 15 minutes and retries once
- If Home Assistant shows an **Automatic commits are blocked** repair, first make sure no Git process is running, then remove the exact lock path shown in the repair. The repair clears automatically after the next successful check
- Check **Settings → System → Repairs**: a rejected Git hook, a commit that cannot be signed, plaintext secrets tracked by Git, or an embedded repository also stop commits until they are resolved. Your changes stay in the working tree
- With SOPS enabled, an edit to a secret file alone is picked up by the periodic check instead of the file watcher, see [Limitations](#️-limitations)
</details>

<details>
<summary><strong>❌ UI-managed dashboards or settings are not included</strong></summary>

Home Assistant stores many UI-managed dashboards and settings in `.storage`,
which is ignored by default because it can also contain credentials and internal
state. Removing `.storage` from `.gitignore` may expose sensitive data. Prefer
YAML-managed dashboards where practical, or review every file carefully before
tracking selected `.storage` content.
</details>

<details>
<summary><strong>❌ Configuration restore is unavailable or fails</strong></summary>

The working tree must be completely clean, including staged, unstaged, and
untracked files. Commit or sync wanted changes, discard unwanted tracked
changes, and handle remaining untracked files before starting the restore again.
Ignored files are not part of the restore and remain untouched.
</details>

<details>
<summary><strong>❌ "Secrets detected" warning</strong></summary>

- Review the flagged files and move sensitive values to `secrets.yaml`
- Ensure `secrets.yaml` is listed in `.gitignore` (it is by default)
- The warning is best-effort, runs when the integration loads, and does not block commits or pushes
- If a credential has already been pushed, revoke or rotate it immediately. Adding the file to `.gitignore` does not remove the credential from existing Git history
- To block commits that contain secrets, use a secret scanner as a [Git hook](#-git-hooks)
- To back up secret files such as `secrets.yaml` without exposing them, enable [SOPS encryption](#-secrets-encryption-with-sops-optional-options-menu-only), so only encrypted copies are committed
</details>

<a id="troubleshooting-git-hook"></a>
<details>
<summary><strong>❌ "A Git hook rejected a commit"</strong></summary>

- The repair names the hook and shows its output. Changes stay uncommitted until the hook accepts them
- If the hook found a problem, for example a secret, fix it. The next automatic or manual commit picks up the changes
- "`pre-commit` not found" or "No such file or directory" means the hook was installed for another environment, see [Git hooks](#-git-hooks). Remove the hook from `.git/hooks/` if Home Assistant cannot run it
</details>

<a id="troubleshooting-large-git-directory"></a>
<details>
<summary><strong>❌ The <code>.git</code> directory is much larger than expected</strong></summary>

Compare `sensor.git_ha_ppens_repo_size` with `sensor.git_ha_ppens_garbage_size`
(both are diagnostic entities on the git-ha-ppens device). A large garbage size
means leftover temporary files from interrupted Git operations, not real
configuration history.

1. Run the `git_ha_ppens.gc` action from **Developer Tools → Actions**, or
   enable **Automatic Git garbage collection** under **Configure → General
   Settings**.
2. Git only removes leftovers older than two weeks. Newer leftovers stay until
   a later run, because they may still belong to a running Git operation.
3. If the garbage keeps growing, check which large files are being changed
   (for example databases or backup archives) and make sure they are listed in
   `.gitignore`.

git-ha-ppens never runs `git gc --prune=now` or `--aggressive`, and never
rewrites history. If a large pack size (not garbage) comes from big files that
were committed in the past, only a manual history rewrite can shrink it, which
git-ha-ppens deliberately does not do.
</details>

---

## 🤝 Contributing

Contributions are welcome! Whether it's bug reports, feature requests, or pull requests — feel free to get involved.

- 🐛 **Bug reports & feature requests:** [GitHub Issues](https://github.com/manuveli/git-ha-ppens/issues)
- 🔀 **Pull requests:** Fork, create a branch, and submit a PR

### Development Setup

1. Clone this repository
2. Symlink or copy `custom_components/git_ha_ppens` into your HA dev instance's `custom_components/` directory
3. Restart Home Assistant
4. Follow Home Assistant's coding conventions (`ruff`, `mypy`)

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).

---

<p align="center">
  Made with ❤️ for the Home Assistant community<br>
  <a href="https://github.com/manuveli/git-ha-ppens">github.com/manuveli/git-ha-ppens</a>
</p>
