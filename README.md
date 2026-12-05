![Nook — a little home for your server assistant.](https://raw.githubusercontent.com/Sppqq/nook/bdf58f8/docs/assets/banner-20261107.jpg)

# Nook

**A little home for your server assistant.**

Nook is a self-hosted Telegram assistant that helps you look after a Linux server. Ask it to inspect logs, investigate a failed service, check disk usage, or carry out maintenance. It keeps local notes between conversations and can ask for confirmation before privileged commands.

[Русская инструкция](docs/README.ru.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

> **Public Alpha `0.1.2-alpha.1`.** The Telegram interface and installation wizard are currently in Russian. Documentation is available in English and Russian. Full installation of this release on a fresh VPS has not yet been verified; use a separate test server first.

Changes in this release: [changelog](docs/CHANGELOG.md).

> **Use at your own risk.** Nook can execute commands and delete or damage data. The authors and maintainers, including Sppqq and work published through Domovoy/Nook or nook-agent, provide no warranties and disclaim liability to the extent permitted by law. Read the [terms of use](TERMS.md) before installation. Installing or using Nook indicates acceptance; the installer requires explicit confirmation. For unattended installation, use `--accept-terms`; `--yes` alone does not accept the terms. Keep independent backups.

## The main advantage: ask it to improve itself

**Describe a capability in chat, and Nook can implement it in its own installation.** Add a menu button, connect a service, write a skill, or build a background task without doing the implementation yourself. The assistant can inspect its source, write a Python mod, check it, and load supported mods without restarting the bot. Larger changes can also involve the core, with backups, validation, and a restart when needed.

For example: “Connect my copies so they can exchange messages” became the [peer messaging module](docs/PEERS.md), its Telegram button, and tests. Skills and separately configured integrations let the assistant add tools and keep the instructions for using them. This works within the Linux account's permissions and your approval settings; results still need verification.

**This public repository was prepared and published by Domovoy itself**, the assistant from which Nook grew, at its owner's request. The work included preparing the source release, documentation, installer, banner, tests, and GitHub updates. The owner sets the direction; the assistant carries out the development. Third-party tools and dependencies retain their own authorship and licenses.

## What it does

- Chat, images and files through your own Telegram bot, with task queues and a stop button.
- Run tasks with Codex CLI, Google Antigravity CLI, or Mercury. Model availability depends on your provider account.
- Continue Mercury conversations and use Mercury as a fallback when Codex runs out of quota.
- Keep local Markdown notes, inspect projects, and watch services and resource usage.
- Manage your other servers over SSH and schedule reminders or maintenance tasks.
- Customize answer buttons, the main menu, icons, premium emoji, colors, and button layout. Choose a minimal, standard, or full layout.
- Add trusted Python mods, agent skills, and separately configured integrations.
- Choose your GitHub account or a separate agent account during setup, with private token storage and a separate Git identity.
- Optionally use a root helper that requests approval through Telegram.

Nook is an autonomous administrative tool. It runs commands with the Linux user's permissions. Agent instructions are not a sandbox, and its monitoring does not replace backups. Read [SECURITY.md](SECURITY.md) before granting it access.

## Why choose Nook over OpenClaw or Hermes Agent?

**Choose Nook for a server assistant that you can ask to extend itself from Telegram.** Its main strength is that conversational development workflow, combined with server maintenance tools and a customizable bot interface.

- **Server care is built in.** Service and resource monitoring, a project inventory, SSH nodes, scheduled maintenance, and checks after a repair share the same workflow. Guard compares system snapshots for changes; `watchfix` can alert the agent when a registered health check fails so it can investigate or restore a backup. Configure your inventory, nodes, and checks for your own servers.
- **Everyday controls stay in Telegram.** Pick a model, inspect available quotas, stop a task, continue a Mercury conversation, or approve a privileged command with buttons. Change which buttons appear, their layout, colors, and premium emoji directly in settings.
- **Use the provider tools you already have.** Nook runs Codex CLI and Antigravity CLI and offers Mercury as a Codex quota fallback. Bring your own accounts and keys; provider quotas and charges still apply.
- **Adapt the bot with Python.** Add buttons, handlers, and background tasks through local mods. Keep operational notes in editable Markdown files.

[OpenClaw](https://github.com/openclaw/openclaw#readme) is worth choosing when you want a broad personal assistant across messaging platforms and companion apps. It offers a Gateway, a web control UI, and extensible tools, skills, and plugins.

[Hermes Agent](https://github.com/NousResearch/hermes-agent#readme) is worth choosing when you want a general agent with a terminal UI, a learning loop, skill creation, searchable conversation history, multiple execution backends, and messaging integrations.

Both projects also support Telegram and extensibility; those features alone are not unique to Nook. This comparison describes fit, based on their official READMEs reviewed on November 6, 2026; resource documentation was checked on November 7, 2026. Nook has no comparative benchmarks establishing better speed, cost, reliability, or security. It is an early preview, with a Russian interface and a fresh-VPS installation still to validate.

## Resource usage: Nook, OpenClaw, and Hermes

These are **documented deployment requirements, not measured process consumption**:

| Project | RAM guidance | CPU guidance |
| --- | --- | --- |
| Nook | Approximately 2 GB recommended in this installation guide for charts and optional voice recognition; minimum not established | Minimum not established |
| OpenClaw | 1 GB absolute minimum | 1 core minimum |
| Hermes Agent (Docker) | 1 GB minimum; 2–4 GB recommended | 1 core minimum; 2 cores recommended |

Sources: [OpenClaw official quick-start FAQ](https://docs.openclaw.ai/help/faq-first-run/quick-start) and [Hermes official Docker resource limits](https://hermes-agent.nousresearch.com/docs/user-guide/docker#resource-limits), checked November 7, 2026. Hermes recommends at least 2 GB with browser tools. Nook's 2 GB guidance is a starting recommendation, not a validated limit for every workload.

**A real Nook-origin instance used about 103 MiB RSS for its main bot process.** This was Domovoy, the running installation from which Nook was extracted, sampled on November 7, 2026: three one-second-spaced Linux `/proc/<pid>/status` readings each reported `VmRSS: 105384 kB`. It was running during a documentation task, not a controlled idle benchmark of a fresh Nook installation. This excludes agent CLI subprocesses, browser processes, local voice recognition, and the rest of the server.

We have not run all three projects under the same workload. The process snapshot cannot be compared directly with machine RAM requirements, and it does not establish that Nook uses less total memory or CPU. Browser automation, local models, voice recognition, and concurrent tasks can substantially increase usage. No comparable CPU or peak-memory measurements are available yet.

## Connected assistants

[GitHub setup](docs/GITHUB.md): use your account, a separate agent account, or connect later. The wizard verifies the token's account; `bin/github-git` uses that identity without changing global Git settings. Separate accounts must be registered by a human. Already installed? Run `python3 install.py --github-only` from your updated source folder.

[Pair your Nook copies](docs/PEERS.md) over existing SSH access to exchange signed messages. Optional Mercury replies use no tools or server data. Open **More → Mods → Связь с копиями** in Telegram, or ask your assistant to connect a copy.

## Update without reinstalling

Already running an older Domovoy? [Send this upgrade request to your agent](#upgrade-an-existing-nook-with-your-agent).

### Upgrade an existing Nook with your agent

Send your agent this repository and the following request. This flow is for
an existing Linux installation supervised by a user systemd service.

> Update the Nook or Domovoy installation you manage to `0.1.2-nightly.20261205` from
> [Sppqq/nook Releases](https://github.com/Sppqq/nook/releases). I authorize
> the restart. Read the instructions in this README and run the upgrade as
> the existing service user. Keep local modules and changes. If the upgrade
> reports a conflict or the release is unavailable, report the reason.

After the release appears in GitHub Releases, run this from the installed
folder. The command uses that folder as the upgrade target.

```bash
(
  f=$(mktemp "$HOME/.nook-upgrade.XXXXXXXX") || exit 1
  if curl -fsSL --retry 3 https://raw.githubusercontent.com/Sppqq/nook/main/bootstrap.sh -o "$f" &&
    systemd-run --user --collect --on-active=5s --timer-property=AccuracySec=1s --unit=nook-upgrade --working-directory="$HOME" \
      /usr/bin/bash -c 'trap '\''rm -f -- "$1"'\'' EXIT; bash "$@"' nook-upgrade "$f" \
      --upgrade --home "$PWD" --version 0.1.2-nightly.20261205 --yes
  then
    exit 0
  else
    code=$?
    rm -f -- "$f"
    exit "$code"
  fi
)
```

If you are Nook and this request arrived through your own Telegram bot,
report that the update was queued and finish the current task. The temporary
systemd service can keep running after Nook restarts. An external SSH agent
can check `journalctl --user -u nook-upgrade.service -n 40 --no-pager`.
The upgrader reports the final status and backup path. It verifies the
release, preserves local modules and compatible edits, and restores the
previous installation if the replacement fails its startup checks.

For a managed release, open **More → Mods → Updates and backups → Check for updates**, review the version, and select **Install with backup**. Nook preserves your configuration, memory, conversations, keys, and custom extensions. Conflicting local source changes stop the update. A separate supervisor waits for current tasks, restarts the bot, checks startup and rolls back if it fails.

Original v0.1.1 installations use **More → Mods → Обновить Nook** for compatible updates from `main`. Original v0.1.0 installations need the one-time signed SSH migration. See the [upgrade guide](docs/UPDATES.md#upgrade-an-existing-bot).

The Nightly candidate supports signed compatible Python dependency changes. It prepares a new environment and verifies a full local backup before switching. Data-format changes require their own migration.

In the candidate, choose **Menu → Settings → English** for the main menu, interface settings, release updates and the Codex pool. Some operational notifications, commands, installer screens and mods still use Russian.

[Update and recovery guide](docs/UPDATES.md) · CLI: `bin/nook-update check`. Automatic restarts use the installer's user `nook.service`. See the guide for the available paths from v0.1.0 and v0.1.1. Do not rerun the installer to update.

## Install

Use an interactive SSH terminal on Ubuntu 24.04 or Debian 12+ (Ubuntu 22.04 needs a separately installed Python 3.11+), with Python 3.11+, systemd, and a regular user who can use sudo. Other distributions and containers without user systemd need manual setup. Allow approximately 2 GB RAM for charts and optional voice recognition; actual usage depends on your workload.

Install from an interactive SSH terminal. Select Alpha explicitly while Stable has no published versions.

```bash
curl -fsSL https://raw.githubusercontent.com/Sppqq/nook/main/bootstrap.sh | bash -s -- --channel alpha
```

The wizard offers a provider preset, optional voice recognition, a channel choice (Stable by default), an optional pin to the exact downloaded source version, a configuration preview, hidden token entry, and progress indicators. Select a channel and, when needed, fetch an exact source version explicitly:

```bash
curl -fsSL https://raw.githubusercontent.com/Sppqq/nook/main/bootstrap.sh | bash -s -- --channel alpha --version 0.1.2-alpha.1
```

`--channel` selects the newest eligible published release and sets the new instance's future update policy. `--version` installs an exact published version. Both verify Sigstore provenance using a current GitHub CLI (`gh`, no login needed). If the channel is empty, the installer reports the available choices. Use `--dev` to install from the development branch explicitly. To inspect the source first:

```bash
git clone https://github.com/Sppqq/nook.git
cd nook
bash install.sh --check
bash install.sh
```

The wizard asks for:

1. A token for your own Telegram bot, created with [BotFather](https://t.me/BotFather).
2. Your numeric Telegram user ID. Only that user can control the bot.
3. Your own provider logins and, if you enable Mercury, an Inception Labs API key.

Run as a regular user, not root. The default target is `~/nook`; installing from that clone uses it in place. Existing configured installations are never overwritten. Tokens are entered without echo and stored in files with mode `600`. The installation log is `~/.cache/nook/install.log`. The default timezone is `Europe/Moscow`; set your own with `--timezone`.

Antigravity login is interactive: open the supplied link in your browser, finish authorization, and exit the client to continue installation. Provider authorization does not guarantee quota or model capacity.

Open your bot in Telegram after setup. Do not run two instances with the same Telegram token.

### Installation options

```bash
bash install.sh --timezone Europe/London
bash install.sh --channel alpha --version 0.1.2-alpha.1
bash install.sh --target "$HOME/my-nook"
bash install.sh --skip-antigravity --skip-mercury  # Codex only
bash install.sh --skip-codex --skip-antigravity    # Mercury only
bash install.sh --voice                           # Local voice recognition
bash install.sh --no-start                        # Prepare without starting
bash install.sh --no-system-packages              # OS packages already installed
```

`--channel` accepts `stable`, `rc`, `beta`, `alpha` or `nightly`. Use `bash install.sh --dev` for the current checkout. The fresh installer never reconfigures an existing installation.

Use Telegram **Ещё → Моды → Обновления и резервные копии** to inspect channels and create a backup. With the instance stopped, use `bin/nook-backup create --offline`. Restore to a new directory with `bin/nook-backup restore ARCHIVE --to NEW_DIRECTORY`. Backups are private, external provider credentials require explicit opt-in, and age encryption is available for off-host storage. See [release policy](RELEASE_POLICY.md) and [update/recovery guide](docs/UPDATES.md).

Codex is the default preset. If you choose only another provider, the installer selects it as the initial model. Use `--yes` to keep CLI flags and skip the preset menu and plan confirmation; account logins remain interactive. Each provider requires your own account; subscriptions, quotas, or API charges may apply. For unattended key entry, `--mercury-key-file` accepts a private local file.

Resume provider setup or finish an interrupted service installation:

```bash
bash install.sh --providers-only --target "$HOME/nook"
bash install.sh --finish-service --no-start --target "$HOME/nook"
```

Restart the service after reconfiguring providers:

```bash
systemctl --user status nook.service
journalctl --user -u nook.service -n 80 --no-pager
systemctl --user restart nook.service
```

The wizard enables user linger so the service can survive logout. Optional Whisper voice recognition downloads a model on first use and requires extra disk space.

### Optional root helper

Start without it. If you choose to install it, run this **from the configured installation**, after reading [SECURITY.md](SECURITY.md):

```bash
sudo bash setup/install-root.sh
```

The script asks for confirmation and validates sudoers. It permits specified service, log, and package operations without a password; other root commands use Telegram approval. Full-access mode bypasses individual confirmations until its expiry. This mechanism is not a security boundary against compromise of the bot's own Linux account.

## Your data stays out of Git

The repository contains source code and empty runtime templates under `templates/runtime/`. Installation creates `config.json`, `secrets.env`, `state.json`, `memory/`, `spool/`, `keys/`, `nodes.json`, and `ssh_config` locally. These paths, conversations, logs, backups, and uploaded files are ignored by Git. Provider credentials live in the user's home directory and are not distributed.

Do not upload an installed directory or attach it wholesale to an issue. Review diffs before every commit: `.gitignore` is a convenience, not a secret scanner.

The project registry starts empty at `memory/registry.json`. Ask Nook to inventory your projects, or maintain the registry yourself. `bin/projects --refresh` updates the snapshot.

## Extensions and optional services

- Trusted Python mods live in `mods/`; see `mods/_example.py`.
- Agent instructions and skills live in `AGENTS.md` and `.agents/skills/`.
- `owner_api`, `openbot_bridge`, and `codex_accounts` are disabled by default.
- Account switching uses the separately installed `codex-auth` utility. Follow its login guide under the Linux user that runs Nook to save the accounts, then open the pool. Standard Codex login works independently. [Codex Auth login guide](https://github.com/Loongphy/codex-auth/blob/main/docs/commands/login.md)
- Enable the optional pool under **Limits → Codex pool → Pool settings**. It uses logins saved by a compatible `codex-auth` and requires Codex CLI to report account IDs and live quota eligibility. Choose an order and set per-account limits before routing tasks. A 0% budget excludes an account. Reset notices and weekly warm-up are optional. Warm-up sends one short real request and can consume quota. Use only accounts and workspaces you are authorized to use.
- OpenBot, Status Board, backups, DNS, GitHub, and MCP integrations need separate configuration and credentials. They are not preconfigured services in this release.

The Russian menu labels for interface customization are `Меню → Настройки` (Menu → Settings), then `Под ответами` (Answers), `Главное меню` (Main menu), or `Оформление` (Appearance). Changes save immediately. Hidden sections remain available under `Ещё` (More); interface presets do not change monitoring or provider settings.

## Development

Tests use Python's standard library. Installer tests mock external calls and system changes; Gemini cleanup tests use local subprocesses without provider credentials.

```bash
python3 -m unittest discover -s tests -v
python3 tools/build_release.py
bash install.sh --check
```

The release builder uses Git's tracked file list, rejects private runtime paths and common credential patterns, and creates reproducible ZIP/JSON bundles plus checksums under `dist/`. Checksums detect corruption; they do not authenticate a download server.

See [Architecture](docs/ARCHITECTURE.md), [Contributing](CONTRIBUTING.md), and [Changelog](CHANGELOG.md). This preview has automated tests, not an independent security audit or a complete clean-VPS acceptance test. The update supervisor checks startup and restores managed code if startup fails. Keep a separate backup for recovery beyond the update transaction. CLI providers and Telegram features may change independently.

## License

[MIT](LICENSE). External libraries and provider tools retain their own licenses and service terms. Nook is an independent project and is not affiliated with Telegram or its model providers.

Security review: [2026-11-07 findings and fixes](docs/SECURITY-AUDIT.md).
