# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Optional "SSH known_hosts path" field in setup and options

### Fixed
- SSH host keys are now kept in a `known_hosts` file next to the SSH key, so they survive Home Assistant container updates and can be managed from `/config`; entries in `~/.ssh/known_hosts` are still honored

## [1.7.1] - 2026-12-07

### Added
- Repair "A Git hook rejected a commit" when one of the repository's own Git hooks, for example a `pre-commit` secret scanner such as detect-secrets, rejects a commit; it shows the hook and its output ([#88](https://github.com/manuveli/git-ha-ppens/issues/88))
- README section on Git hooks: which hooks run, what they need inside Home Assistant, a detect-secrets example and troubleshooting ([#88](https://github.com/manuveli/git-ha-ppens/issues/88))

### Fixed
- A Git hook whose output contains "Permission denied" no longer raises the remote credentials repair ([#88](https://github.com/manuveli/git-ha-ppens/issues/88))
- With commit signing, a merge commit rejected by a Git hook during a pull or push is aborted cleanly and no longer reported as a rejected push ([#88](https://github.com/manuveli/git-ha-ppens/issues/88))

## [1.7.0] - 2026-12-07

### Added
- Optional SOPS/age encryption of secret files such as `secrets.yaml`: only encrypted copies are committed, with key generation and rotation, an optional verified sops download, `encrypt_secrets`/`decrypt_secrets` actions, and SOPS status entities. Disabled by default; existing installations are unaffected. Thanks to [@JtheGunner](https://github.com/JtheGunner) ([#86](https://github.com/manuveli/git-ha-ppens/issues/86), [#96](https://github.com/manuveli/git-ha-ppens/issues/96), [#97](https://github.com/manuveli/git-ha-ppens/issues/97))
- Repair that explains why secrets could not be encrypted or decrypted; it clears itself once SOPS works again ([#86](https://github.com/manuveli/git-ha-ppens/issues/86))

### Fixed
- A failed pull now names the conflicting files instead of only showing the fetch output ([#86](https://github.com/manuveli/git-ha-ppens/issues/86))

## [1.6.0] - 2026-11-30

### Added
- Optional SSH commit signing: a new "Commit signing" options step signs every commit git-ha-ppens creates (including backup, merge and restore commits) so Git hosts can show them as verified. Disabled by default; existing installations are unaffected ([#85](https://github.com/manuveli/git-ha-ppens/issues/85))
- Repair that explains why commits cannot be signed; while signing is enabled, git-ha-ppens never falls back to unsigned commits ([#85](https://github.com/manuveli/git-ha-ppens/issues/85))

## [1.5.3] - 2026-11-25

### Added
- Raise a Home Assistant repair when the Git remote rejects a push (for example GitHub email privacy, a protected branch, an oversized file, or a diverged history that cannot be merged automatically), with the remote response and steps to resolve it. It clears itself after the next successful push. Thanks to [@olli-dot-dev](https://github.com/olli-dot-dev) ([#95](https://github.com/manuveli/git-ha-ppens/issues/95))

### Fixed
- Pushes rejected by a remote policy (email privacy, protected branch, file size limit) no longer attempt a pointless fetch and merge that hid the actual reason, and a rejected first push to an empty remote now reports the rejection instead of "couldn't find remote ref" ([#95](https://github.com/manuveli/git-ha-ppens/issues/95))

## [1.5.2] - 2026-11-17

### Fixed
- New repositories now use the default branch of the configured remote (for example `master`) instead of always creating `main`. Repositories that already have commits keep their current branch ([#92](https://github.com/manuveli/git-ha-ppens/issues/92))

## [1.5.1] - 2026-11-17

### Added
- Plain `http://` remotes are now accepted for self-hosted Git servers in the local network (private, loopback, link-local and CGNAT/Tailscale IP addresses, `localhost`, single-label names, and `.local`/`.lan`/`.home.arpa`/`.internal` names), including token authentication ([#91](https://github.com/manuveli/git-ha-ppens/issues/91))

### Changed
- `http://` remotes pointing to other hosts are rejected with a dedicated error so tokens are never sent over the internet unencrypted ([#91](https://github.com/manuveli/git-ha-ppens/issues/91))
- Documented setup examples for self-hosted Git servers such as Gitea and Forgejo ([#91](https://github.com/manuveli/git-ha-ppens/issues/91))

## [1.5.0] - 2026-11-17

### Added
- Add a `git_ha_ppens.gc` action that runs a standard, non-aggressive `git gc` to remove leftover temporary Git files older than two weeks, without rewriting history. Thanks to [@seebaer1976](https://github.com/seebaer1976) ([#93](https://github.com/manuveli/git-ha-ppens/issues/93))
- Add optional scheduled garbage collection (`auto_gc`, every 1–30 days, disabled by default) to the general options ([#93](https://github.com/manuveli/git-ha-ppens/issues/93))
- Add diagnostic `repo_size` and `garbage_size` sensors, a `git_ha_ppens_gc` event, and repository size details in diagnostics ([#93](https://github.com/manuveli/git-ha-ppens/issues/93))
- Raise a repair when more than 1 GiB of leftover Git data accumulates ([#93](https://github.com/manuveli/git-ha-ppens/issues/93))

## [1.4.2] - 2026-11-17

### Added
- Raise a Home Assistant repair when the Git remote rejects the configured credentials (for example an expired or revoked access token) during fetch, pull, or push. Token setups can enter and verify a new token directly in the repair; it clears itself after the next successful synchronization. Thanks to [@olli-dot-dev](https://github.com/olli-dot-dev) ([#90](https://github.com/manuveli/git-ha-ppens/issues/90))

## [1.4.1] - 2026-09-20

### Fixed
- Exclude Home Assistant Core/Container backup archives from the live configuration repository, safely migrate already tracked archives out of the Git index, and preserve user-managed ignore rules and unrelated repository state ([#84](https://github.com/manuveli/git-ha-ppens/issues/84)).

## [1.4.0] - 2026-09-20

### Added
- Add a reversible Home Assistant repair that safely migrates eligible ESPHome Device Builder repositories into the main repository, preserves recovery data, and blocks ambiguous or unsafe layouts. ([#83](https://github.com/manuveli/git-ha-ppens/issues/83))

## [1.3.2] - 2026-09-19

### Fixed
- Detect and block undeclared embedded Git repositories, provide an actionable Home Assistant repair, and auto-push clean commits created by external tools such as ESPHome. ([#83](https://github.com/manuveli/git-ha-ppens/issues/83))

## [1.3.1] - 2026-09-09

### Fixed
- Automatically recover divergent repositories after a pre-deploy rejection by using deterministic merge pulls, aborting conflicts cleanly, and publishing validated recovery merges when Auto-Push is enabled ([#82](https://github.com/manuveli/git-ha-ppens/issues/82)).

## [1.3.0] - 2026-09-01

### Fixed
- Validate remote commits merged during push conflict recovery, roll back failed pre-deploy checks, and remove the automatic force-push fallback (#82)

## [1.2.2] - 2026-08-05

### Fixed
- Safely recover stale regular Git index locks, retry missed periodic auto-commits, and surface an actionable Home Assistant repair when recovery fails ([#81](https://github.com/manuveli/git-ha-ppens/issues/81)).

## [1.2.1] - 2026-08-01

### Fixed
- Fixed structured AI conversation errors being used as commit messages while preserving permissive message formatting and deterministic fallback commits. (#80)

## [1.2.0] - 2026-07-29

### Added
- Add configurable HTTPS token authentication usernames for GitHub, GitLab, Bitbucket, and other providers (#78).

### Changed
- Use Home Assistant's dedicated conversation-agent selector in setup and options flows (#78).

### Security
- Percent-encode HTTPS token credentials and redact credential-bearing remote URLs from logs, errors, and diagnostics (#78).

## [1.1.2] - 2026-07-28

### Fixed
- Prevent catastrophic regex backtracking during AI URL credential redaction and move AI context preparation off the Home Assistant event loop ([#79](https://github.com/manuveli/git-ha-ppens/issues/79)).

## [1.1.1] - 2026-07-15

### Fixed
- Prevent URL credential redaction from consuming following structured-data fields (#77).

### Security
- Use non-persistent, prompt-local placeholders to distinguish changed secrets without exposing stable fingerprints (#77).

## [1.1.0] - 2026-07-14

### Fixed
- Improve AI commit-message context by distributing the bounded diff across changed files and compacting long structured-data lines (#77)

### Security
- Redact common credentials, token formats, authorization headers, credential-bearing URLs, and private keys from AI commit-message prompts on a best-effort basis (#77)

## [1.0.1] - 2026-07-12

### Fixed
- Show the current HEAD above the configuration restore selector while keeping it non-selectable
- Clarify in all translations and documentation that selecting the first earlier commit restores the state before the latest change

## [1.0.0] - 2026-07-11

> 🎉 **git-ha-ppens 1.0.0 is here!**
>
> Version 1.0 marks the first stable major release of git-ha-ppens. The new Configuration Restore workflow completes the GitOps lifecycle in Home Assistant, making it possible to safely return to any previous tracked configuration directly from the UI while preserving Git history.

### Added
- Add a native, confirmation-based UI for restoring the tracked configuration tree from a recent commit or an older SHA without rewriting Git history
- Add bounded commit and file previews, mandatory Home Assistant validation for live-configuration restores, optional remote push, and the `git_ha_ppens_restore` event
- Security: Block historical restores while staged, unstaged, or untracked changes exist and roll back failed restores to the exact original `HEAD`

## [0.9.1] - 2026-07-08

### Fixed
- Make stable entity IDs multi-entry safe by using repo-based IDs for additional git-ha-ppens config entries (#75)
- Make the #74 button entity ID migration entry-aware so multiple config entries are not migrated to the same button IDs (#75)

## [0.9.0] - 2026-06-28

### Fixed
- Use stable, language-independent entity IDs for git-ha-ppens entities so button IDs are no longer derived from Home Assistant areas, device names, or translations (#74)
- BREAKING: Automatically migrate existing git-ha-ppens button entity IDs to button.git_ha_ppens_push, button.git_ha_ppens_pull, button.git_ha_ppens_fetch, and button.git_ha_ppens_discard_changes when those target IDs are free. Existing automations, dashboards, scripts and other external references to the old button entity IDs must be updated manually (#74)

## [0.8.3] - 2026-06-11

### Added
- Include changed file paths in successful commit and pull events (#74)

## [0.8.2] - 2026-06-10

### Added
- Add a service and optional button to discard tracked local changes (#72)

### Fixed
- Update the button platform device version during release preparation

## [0.8.1] - 2026-06-10

### Fixed
- Make the Push button commit pending changes using the configured standard or AI commit message before pushing (#73)

## [0.8.0] - 2026-06-10

### Added
- Add native Home Assistant buttons for Push, Pull, and Fetch (#73)

## [0.7.1] - 2026-06-09

### Fixed
- Persist last fetch, pull, and push timestamps across Home Assistant restarts (#71)

## [0.7.0] - 2026-05-31

### Added
- Optional pre-deploy check: when enabled, a Home Assistant configuration check runs after a pull/auto-pull. If the check fails, the pull is rolled back (`git reset --hard`) to the last working state, a `git_ha_ppens_check_failed` event is fired, and a persistent notification surfaces the errors — blocking broken remote changes from reaching the live system (#69)
- New `pre_deploy_check` option in setup and configuration UI (default off)

## [0.6.5] - 2026-05-13

### Fixed
- Moved blocking `.gitignore` file read out of the Home Assistant event loop to prevent `Detected blocking call to read_text` warnings (#68)

## [0.6.4] - 2026-05-11

### Fixed
- Corrected misleading `ai_agent_id` field description — leaving it empty disables AI commit messages instead of using a default agent (#66)
- Added missing AI-related field translations for German (de.json)

## [0.6.3] - 2026-05-11

### Fixed
- File watcher now reads ignore patterns from `.gitignore` on disk instead of using a hardcoded list — removing an entry from `.gitignore` (e.g. `.storage`) now correctly enables auto-commit for those files

## [0.6.2] - 2026-05-10

### Fixed
- `.gitignore` defaults were re-applied on every HA restart, overwriting manual user edits and potentially removing user-added files from tracking

## [0.6.1] - 2026-05-10

### Added
- Periodic `git fetch` with configurable `fetch_interval` (default 300s)
- New sensors: Last Fetch Time, Last Pull Time, Last Push Time, Commits Behind, Commits Ahead
- New `git_ha_ppens.fetch` service for manual fetch without merge
- `fetch_interval` option in setup and configuration UI

### Fixed
- Auto-pull never triggered because status polling did not fetch from remote first
- JSON syntax error in `strings.json` (duplicate `ssh_key_path` key)

## [0.5.0] - 2026-04-18

### Added
- Added Hindi (`hi`), Portuguese (`pt`) and Turkish (`tr`) translations for the config and options flows, entity names and error messages.

## [0.4.4] - 2026-04-18

### Added
- Added Changelog Functionality

## [0.4.3] - 2026-04-06

### Added
- Spanish, French, and Italian translations (i18n)

### Fixed
- Aligned `WATCHER_IGNORE_PATTERNS` with `DEFAULT_GITIGNORE_ENTRIES`
- Excluded `CLAUDE.md` from repository tracking

## [0.4.2] - 2026-04-03

### Added
- HACS integration icon added to repository root

### Fixed
- AI commit message failures caused by Jinja2 syntax in diffs
- Icon path corrected for HACS logo display

## [0.4.1] - 2026-04-01

### Fixed
- Missing comma in configuration caused parse error

## [0.4.0] - 2026-04-01

### Added
- AI-powered commit message generation via Home Assistant conversation service
- German translation

## [0.3.1] - 2026-03-31

### Added
- Configurable `.gitignore` entries editable through the options flow after setup

## [0.3.0] - 2026-03-31

### Added
- Configurable `.gitignore` entries editable during setup
- `.ssh/` added to default gitignore and file watcher exclusions
- Editor swap files (`*.swp`, `*.swo`) added to default gitignore entries

## [0.2.5] - 2026-03-30

### Added
- Repository link displayed on the service info page

## [0.2.4] - 2026-03-28

### Fixed
- Tracked files correctly untracked when `.gitignore` is updated
- `__pycache__/` and `*.pyc` excluded via gitignore
- `www/snapshots/` exclusion corrected

## [0.2.3] - 2026-03-27

### Fixed
- "Not in a git directory" error on Docker installations

## [0.2.2] - 2026-03-26

### Added
- `zigbee2mqtt/coordinator_backup.json` added to default gitignore entries
- MIT LICENSE file

## [0.2.1] - 2026-03-26

### Changed
- Release artifacts now include both a versioned zip and a static `git_ha_ppens.zip`

## [0.2.0] - 2026-03-26

### Changed
- Updated integration logo

## [0.1.0] - 2026-03-25

### Added
- Initial release
- Automatic commit/push on file changes via file watcher
- Auto-pull from remote repository
- Sensors: `last_commit`, `last_commit_time`, `uncommitted_changes`, `branch`, `remote_status`, `dirty`
- Remote configuration with HTTPS token and SSH key auth
- Default `.gitignore` entries for common HA files
- Automated release workflow for HACS

[Unreleased]: https://github.com/manuveli/git-ha-ppens/compare/v1.7.1...HEAD
[1.7.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.5.3...v1.6.0
[1.5.3]: https://github.com/manuveli/git-ha-ppens/compare/v1.5.2...v1.5.3
[1.5.2]: https://github.com/manuveli/git-ha-ppens/compare/v1.5.1...v1.5.2
[1.5.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.4.2...v1.5.0
[1.4.2]: https://github.com/manuveli/git-ha-ppens/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.3.2...v1.4.0
[1.3.2]: https://github.com/manuveli/git-ha-ppens/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.2.2...v1.3.0
[1.2.2]: https://github.com/manuveli/git-ha-ppens/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.1.2...v1.2.0
[1.1.2]: https://github.com/manuveli/git-ha-ppens/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/manuveli/git-ha-ppens/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/manuveli/git-ha-ppens/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.9.1...v1.0.0
[0.9.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.8.3...v0.9.0
[0.8.3]: https://github.com/manuveli/git-ha-ppens/compare/v0.8.2...v0.8.3
[0.8.2]: https://github.com/manuveli/git-ha-ppens/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.6.5...v0.7.0
[0.6.5]: https://github.com/manuveli/git-ha-ppens/compare/v0.6.4...v0.6.5
[0.6.4]: https://github.com/manuveli/git-ha-ppens/compare/v0.6.3...v0.6.4
[0.6.3]: https://github.com/manuveli/git-ha-ppens/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/manuveli/git-ha-ppens/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.5.0...v0.6.1
[0.5.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.4.4...v0.5.0
[0.4.4]: https://github.com/manuveli/git-ha-ppens/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/manuveli/git-ha-ppens/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/manuveli/git-ha-ppens/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.5...v0.3.0
[0.2.5]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/manuveli/git-ha-ppens/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/manuveli/git-ha-ppens/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/manuveli/git-ha-ppens/releases/tag/v0.1.0
