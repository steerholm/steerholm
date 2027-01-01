# Changelog

All notable changes to Steerholm are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and the project uses
[Semantic Versioning](https://semver.org/).

The release workflow publishes the section for the tagged version as its GitHub
release notes, so update the entry for the version you're about to tag **before**
tagging it. At tag time, rename `[Unreleased]` to the version and date.

## [Unreleased]

Steerholm now installs once per machine, as system services, instead of per
user. Installing or updating moves a per-user install into it: see
[Moving from a per-user install](https://docs.steerholm.ai/getting-started/installation#moving-from-a-per-user-install).

### Added

- A system install: the daemon runs as a service under an account of its own
  (`steerholm` on Linux, `_steerholm` on macOS, `NT SERVICE\Steerholm` on
  Windows), starts at boot whether or not anyone is signed in, and restarts if
  it crashes. A second service, the spawner, starts each stdio server as the
  account that added it.
- The `steerholm` group: its members can use Steerholm, and the install adds
  the person who ran it. Anyone else is refused.
- Installing or updating from a per-user install (0.1.2 and earlier) stops and
  removes the person's own daemon and moves their servers, agents, keys and
  grants into the system install, keeping their old folder as
  `….imported`. Agents whose keys were in the OS keyring are named, to reissue
  with `holm rotate agent`.
- `holm update config` and `holm update set --check on|off`: whether `holm`
  looks for new releases once a day, for everyone on the machine.
  `STEERHOLM_NO_UPDATE_CHECK=1` still turns it off for one person.
- The daemon's environment file (`/etc/steerholm/environment`, or
  `%ProgramData%\Steerholm\environment` on Windows), where you set a proxy for
  its connections to remote servers.
- The daemon trusts the OS's certificate store, so a root certificate a
  company or an antivirus installed is trusted with nothing to set.
- A [Security model](https://docs.steerholm.ai/concepts/security-model) page,
  and `SECURITY.md` for reporting vulnerabilities.
- Releases are signed: each release's `checksums.txt` carries a minisign
  signature from an Ed25519 key and one from an SLH-DSA (post-quantum) key.
  `holm update` checks the Ed25519 signature, refuses a release that is
  unsigned or signed by a key it doesn't trust, then downloads the install
  script and the archive itself, checks both, and installs that archive. The
  keys and how to check a release by hand are in
  [Release signatures](https://docs.steerholm.ai/reference/release-signatures).
- GitHub build provenance, signed by Sigstore, for each archive and install
  and uninstall script (each file `checksums.txt` names): check where one was
  built with `gh attestation verify`, as
  [Release signatures](https://docs.steerholm.ai/reference/release-signatures)
  shows. `holm` does not use it.
- Servers and agents record their owner: the account that added them, shown by
  `holm list` and `holm show`. A server runs as its owner. Existing ones get the
  account they ran as. Root, SYSTEM, LocalService and NetworkService
  cannot add servers, and other system accounts cannot add servers that run a command.

### Changed

- The install scripts, `holm update`, `holm start` and `holm stop` need an
  administrator: they ask for `sudo`, or a UAC prompt on Windows. The install
  is now
  `curl -fsSL https://releases.steerholm.ai/download/latest/install.sh | sudo bash`,
  or on Windows
  `irm https://releases.steerholm.ai/download/latest/install.ps1 | iex` in
  PowerShell as an administrator.
- Every download, the scripts included, and every release lookup is from
  `releases.steerholm.ai`: `/download/latest/<file>` for the latest release,
  `/download/<tag>/<file>` for a given one. `holm` and the scripts no longer ask
  the GitHub API, and the scripts are no longer at `steerholm.ai/install.sh`
  and `steerholm.ai/install.ps1`.
- The state is in the system install's folder, readable only by the daemon's
  account: `/var/lib/steerholm`, `/Library/Application Support/Steerholm`, or
  `%ProgramData%\Steerholm\state`. The CLI's update check is cached per person
  in their cache folder.
- The daemon's log: `sudo journalctl -u steerholm` on Linux,
  `/Library/Logs/Steerholm` on macOS, `%ProgramData%\Steerholm\logs` on
  Windows. On macOS and Windows it is rotated (10 MB, three kept) and also
  holds output that went nowhere before, tracebacks included.
- `holm status` says the same on every OS and exits with the LSB codes: 0
  running; 1 failed, restarting, or running but not answering; 3 not running
  (was 0); 4 when you may not use Steerholm.
- The uninstall scripts keep the state, the logs, the environment file, the
  daemon's account (on Linux and macOS) and the `steerholm` group; `--purge` (`-Purge` on Windows)
  removes them too, apart from Linux's logs, which are in the systemd journal.
- With `STEERHOLM_CONFIG_DIR` set, the CLI talks to the daemon serving that
  folder (`holm serve`), even beside the system install, and `holm start`,
  `holm stop` and `holm update` refuse to run (`--check` still works). Unset it
  to use the system install. On Windows, while the system install's daemon
  runs, commands with it set refuse.
- A stdio server runs as its owner whether or not they're signed in, so it
  can't use what exists only in a sign-in (the macOS Keychain, Windows
  Credential Manager, a running ssh-agent, Windows network sign-in): give those
  with `--env` or a file.
- On Windows, a Microsoft Entra ID account cannot add a server with a command.
- A stdio server starts with a defined environment instead of the daemon's
  whole one: the account variables the MCP SDK passes on (`HOME`, `USER`,
  `PATH`, ...), read when it starts — from your login shell on Linux and macOS,
  from your account settings on Windows — and its `--env`. Give it any other
  variable it needs with `--env`. A server that used another variable from
  your environment needs it given with `--env`.
- Every `holm` command that reads or changes servers, agents, grants or the
  audit log goes to the running daemon, over a local channel only members of
  the `steerholm` group can use, and the daemon applies a change as part of the request. With the
  daemon stopped they say so and change nothing; before, they read and wrote
  the files directly and a change applied when the daemon next started.
- `holm log --follow` gets each decision from the daemon as it is recorded,
  instead of watching the log files.
- The daemon upgrades the stored data when a new version first starts, instead
  of the installer doing it, so an update arriving any other way upgrades it the
  same way. If the upgrade fails — or `config.json` cannot be loaded — the
  daemon keeps running without serving agents, and every `holm` command,
  `holm status` included, gives the reason; it no longer exits for the service
  manager to restart.
- The daemon reads `config.json` once, when it starts, and keeps it in memory;
  every change goes through it. A change that fails to save — a full disk —
  leaves the daemon's configuration as it was. Editing the file by hand while
  the daemon runs now takes effect at the next restart.
- Neither `holm update` nor the install scripts install a release older than
  the one installed; before, `holm update --tag` and `--force` could go back,
  and so could the scripts for a named version.
- `holm update --force` is now `holm update --reinstall`: it reinstalls the
  installed version, to repair it, and takes no `--tag` or `--check`. Before,
  `--force` installed the latest release, or `--tag`'s, even when it was not
  newer.

### Removed

- The per-user install: the systemd user service, the launchd agent and the
  Windows logon task, and `holm` in `~/.local/bin` or
  `%LOCALAPPDATA%\steerholm\bin`.
- `holm migrate`, which the installers used to run. The daemon does it.
- The `control-token` file and the daemon's HTTP control route. The CLI reaches
  the daemon over the local channel instead; the daemon deletes a token left by
  an earlier version when it starts.

### Fixed

- On Windows, a server's `--command` lost its backslashes: it was split as a
  POSIX shell splits words, so `C:\tools\server.exe` became
  `C:toolsserver.exe` and the server did not start. It is now split as Windows
  programs split their arguments, where only double quotes group words. A
  server whose command grouped words with single quotes needs its command
  given again with double quotes, with `holm modify server <name> --command`.
- Grants on a tool are additive, as documented: a call is allowed when any of
  the agent's grants on that server that match the tool accepts its arguments.
  Before, only the first matching grant was checked, so a later, wider grant
  could be ignored.
- A tool that more than one granted server provides is called on the server
  whose grants match the tool's name. Before, the call went to the first
  granted server with a tool of that name and could be denied there, although
  the agent was shown the tool. If the server whose grants match is down, the
  call reports it unavailable rather than being denied on another; a down
  server without a grant for the tool no longer makes a call it could not have
  allowed report it unavailable.
- `holm grant` refuses a `--tool` pattern, or an `--args` pattern or regular
  expression, that cannot be used, such as `[z-a]`. Before, it was accepted,
  and calls it applied to failed with an error instead of being checked against
  the agent's other grants. One already in a policy now matches nothing, and
  the daemon's log says so.
- A negated class ending in `-`, such as `[!a-]`, matches as it reads. Before,
  the `-` ran into the separator after it: `[!a-]` could not be used, and
  `[!+-]` also refused `,` and `.`.
- When the daemon shuts down it stops its MCP servers as MCP defines, closing
  their input and ending any that don't exit along with what they started.
  Before, it killed each server's main process only, which could leave the
  processes it started running.
- A call that policy allowed but the server then failed is logged as `error`,
  not `allowed`, so `holm log --status error` finds it.
- `holm list servers` and `show server` show `starting` for servers the daemon
  is about to start or is restarting, not `stopped`.
- A call to a tool on a server the agent is not granted is logged with that as
  the reason, naming the server; it was logged as "not found". The agent is told
  only that it has no such tool.
- `--tool` patterns follow the same glob rule as argument constraints, so `*` no
  longer matches `/` in a tool name.
- `holm grant` refuses an agent whose policy file cannot be read, instead of
  writing a new policy over it that held only the new grant and dropped the
  rest. `holm revoke` refuses it too, instead of reporting nothing to revoke.
- `holm remove server` revokes every agent's grants before it removes the
  server. A failure part-way used to leave grants on a server that no longer
  existed, with no command able to reach them; now the server stays, and running
  the command again finishes. An agent whose policy cannot be read is named
  rather than skipped silently.
- `config.json` and policy files are written to a temporary file and renamed
  into place, so a full disk or a failing drive during a save no longer leaves
  them cut off.
- Windows: a non-ASCII value in `config.json` (an `--env` value, a path) no
  longer makes it unreadable after the next change. State is now written as
  UTF-8; files written by earlier versions are still read.

## [0.1.2] - 2026-10-19

Changes since 0.1.1. The installer migrates your stored data to the new layout
and keeps a copy of the previous one in `.pre-migration`.

### Added

- An audit log of every tool call an agent makes through Steerholm: which agent,
  server and tool, and whether policy allowed it, denied it, or the server
  failed. `holm log` reads it, with or without the daemon running (filter with
  `--agent`, `--server` and `--status`; `-n` for how many), and `holm log
  --follow` watches calls as they happen. History is rotated and retained: see
  the limits with `holm log config`, change them with `holm log set
  --max-files N --max-age-days N`.
- `holm modify server` changes a server in place (`--command`, `--url`, `--env`,
  `--unset`) and keeps its id and every agent's grants.
- Agents and servers have permanent ids, shown by `holm show`, kept across key
  rotation. `holm log --agent` accepts an id.
- Pre-releases: `holm update` does not install them; `holm update --tag <tag>`
  does.

### Changed

- The daemon answers as soon as it starts and brings its MCP servers up in the
  background. `holm add server`, `modify server`, `remove server` and `log set`
  return as soon as the daemon has the change, print which servers are starting
  or stopping, and the daemon applies it in the background. `holm list servers`
  and `holm show server` show a server as `starting` while it comes up, or why
  it failed.
- A tool call to a tool that no answering server provides, while a server the
  agent may use is down or failed, is reported as `SERVER_UNAVAILABLE` naming
  that server and logged as `error`, instead of as a denial.
- Agent key hashes are stored in `config.json` instead of the OS keyring, and the
  daemon's control token is a file in the config directory.
- Unknown keys in `config.json` are rejected instead of ignored.
- The documentation for the newest version is served at `/latest`.
- Documentation updates and alignment.
- Old notation cleanup.

### Fixed

- A `config.json` that cannot be loaded (a mistyped key, a truncated file) is
  refused with a message naming the problem. It used to be treated as empty, and
  the next change overwrote every server and agent in it.
- Stored data written by a different version is refused with a message, instead
  of being misread.
- `holm add agent` works where no OS keyring is available, such as headless
  Linux, where it failed with "No recommended backend was available".
- The installer keeps the daemon stopped for the whole install, so it cannot
  restart on the new binary before the stored data is ready.
- Linux: `holm status`, `stop`, `start` and `update` work on systems whose
  OpenSSL is newer than the one bundled with Steerholm (Ubuntu 26.04), and MCP
  servers no longer load Steerholm's bundled libraries.
- `holm update` no longer ends with a `zlib.error` traceback and exit code 1
  after a successful update. An update started from 0.1.0 or 0.1.1 still runs
  that version's updater, so the installer ends it once the new version is in
  place: on Linux and macOS the shell reports "Terminated" (exit 143) for that
  one update, after "Updated Steerholm to …"; on Windows it exits with code 0.
- Windows: `holm stop` stops the daemon and the MCP servers it started.
- Windows: the installer registers the logon task over SSH, where it failed with
  "No mapping between account names and security IDs". The daemon still starts
  only in a signed-in desktop session (console, Remote Desktop or VNC).
- Windows: a failed install run with `irm … | iex` no longer closes the
  PowerShell window, taking the error with it.
- `holm update` and the installers say what the release server answered when
  it refuses (for example a rate limit) or cannot be reached, instead of a
  traceback or a bare `curl` error.

### Security

- Grants are tied to permanent ids instead of names. A server or agent removed and
  added again under the same name starts with no grants; removing a server used
  to leave its grants in place for whatever took the name next.
- Glob argument policies now match as documented: `*` and `?` stay within one
  path level and `**` crosses levels. `*` used to cross levels, so `/srv/*`
  allowed `/srv/a/b`. **A grant that relied on that needs `**`** — this applies
  to URLs and free text too: `url=https://example.com/*` no longer matches
  deeper paths, and `message=*` no longer matches a value containing `/`.
- A value with a `..` path segment no longer matches a glob policy unless the
  pattern contains `..` itself. `/srv/../etc/passwd` used to satisfy both
  `/srv/*` and `/srv/**`.
- A negated character class (`[!a]`) no longer matches a path separator.
- If `checksums.txt` cannot be downloaded, `holm update` and the installers stop
  instead of installing without verifying the download.

## [0.1.2-rc.4] - 2026-10-19

Pre-release. Changes since 0.1.2-rc.3.

### Changed

- `holm add server`, `modify server`, `remove server` and `log set` return as
  soon as the daemon has the change, and the daemon applies it in the
  background. They print which servers are starting or stopping; `holm show
  server` shows when one is up, or why it failed. They waited while a new
  server started, and a first `npx` run could outlast that wait and report
  "Could not reach the daemon to apply the change: timed out" for a change that
  had been made.
- A tool call to a tool that no answering server provides, while a server the
  agent may use is down or failed, is reported as `SERVER_UNAVAILABLE` naming
  that server and logged as `error` — that server may be the one with the tool.
  It was reported as "not found on any docked server" and logged as a denial.

### Fixed

- Documentation: a refused or failed tool call comes back as a tool result with
  `isError: true` and the reason as its text, as it has since 0.1.0 — not as a
  JSON-RPC error with code `-31001`/`-31002`, which applies only to other
  requests. `holm grant` takes several argument policies by repeating `--args`,
  not by listing them after one. A crashed daemon is restarted on Linux and
  macOS; on Windows it stays down until the next sign-in or `holm start`.

### Security

- Glob argument policies now match as documented: `*` and `?` stay within one
  path level and `**` crosses levels. `*` used to cross levels, so `/srv/*`
  allowed `/srv/a/b`. **A grant that relied on that needs `**`** — this applies
  to URLs and free text too: `url=https://example.com/*` no longer matches
  deeper paths, and `message=*` no longer matches a value containing `/`.
- A value with a `..` path segment no longer matches a glob policy unless the
  pattern contains `..` itself. `/srv/../etc/passwd` used to satisfy both
  `/srv/*` and `/srv/**`.
- A negated character class (`[!a]`) no longer matches a path separator.

## [0.1.2-rc.3] - 2026-10-18

Pre-release. Changes since 0.1.2-rc.2.

### Changed

- The daemon answers as soon as it starts and brings its MCP servers up in the
  background, instead of starting every server before it opens its port. While a
  server comes up, `holm list servers` and `holm show server` show it as
  `starting`. An agent that connects right after the daemon starts may see a
  server's tools appear a moment later.

### Fixed

- The installer no longer reports "Daemon did not answer on 127.0.0.1:4767
  within 10s" when the daemon was only waiting for a slow server to start (an
  `npx` server downloading its package on a fresh machine).
- Windows: updating from 0.1.0, 0.1.1, 0.1.2-rc.1 or 0.1.2-rc.2 no longer ends
  with a `zlib.error` traceback and exit code 1; the installer now ends the
  previous version's updater as intended, with exit code 0.
- Windows: `holm stop` stops the daemon and the MCP servers it started. It
  reported "Daemon is still listening on 127.0.0.1:4767" and left them running.
- Stopping the daemon while servers are still starting no longer leaves those
  server processes running.

## [0.1.2-rc.2] - 2026-10-17

Pre-release. Changes since 0.1.2-rc.1.

### Fixed

- Windows: installing or updating no longer stops at the migration step with
  "something is listening on 127.0.0.1:4767" when nothing is.
- Linux: `holm status`, `stop`, `start` and `update` work on systems whose
  OpenSSL is newer than the one bundled with Steerholm (Ubuntu 26.04), and MCP
  servers no longer load Steerholm's bundled libraries.
- `holm update` no longer ends with a `zlib.error` traceback and exit code 1
  after a successful update. An update started from 0.1.0, 0.1.1 or 0.1.2-rc.1
  still runs that version's updater, so the installer ends it once the new
  version is in place: on Linux and macOS the shell reports "Terminated" (exit
  143) for that one update, after "Updated Steerholm to …".
- Windows: the installer registers the logon task over SSH, where it failed with
  "No mapping between account names and security IDs". The daemon still starts
  only in a signed-in desktop session (console, Remote Desktop or VNC).
- Windows: refusing stored data from another version now names the PowerShell
  installer instead of the bash one.
- Windows: a failed install run with `irm … | iex` no longer closes the
  PowerShell window, taking the error with it.
- `holm update` and the installers say what the release server answered when
  it refuses (for example a rate limit) or cannot be reached, instead of a
  traceback or a bare `curl` error.

### Security

- If `checksums.txt` cannot be downloaded, `holm update` and the installers stop
  instead of installing without verifying the download.

## [0.1.2-rc.1] - 2026-09-30

Pre-release. Release candidates may still change how stored data is migrated;
if you test one, you may have to start fresh.

### Added

- An audit log of every tool call an agent makes through Steerholm: which agent,
  server and tool, and whether policy allowed it, denied it, or the server
  failed. `holm log` reads it, with or without the daemon running (filter with
  `--agent`, `--server` and `--status`; `-n` for how many), and `holm log
  --follow` watches calls as they happen. History is rotated and retained: see
  the limits with `holm log config`, change them with `holm log set
  --max-files N --max-age-days N`.
- `holm modify server` changes a server in place (`--command`, `--url`, `--env`,
  `--unset`) and keeps its id and every agent's grants.
- Agents and servers have permanent ids, shown by `holm show`, kept across key
  rotation. `holm log --agent` accepts an id.
- The installer migrates stored data to the new layout, keeping a copy of the
  previous layout in `.pre-migration` for inspection.
- Pre-releases: `holm update` does not install them; `holm update --tag <tag>`
  does.

### Changed

- Agent key hashes are stored in `config.json` instead of the OS keyring, and the
  daemon's control token is a file in the config directory.
- Unknown keys in `config.json` are rejected instead of ignored.
- The documentation for the newest version is served at `/latest`.

### Fixed

- A `config.json` that cannot be loaded (a mistyped key, a truncated file) is
  refused with a message naming the problem. It used to be treated as empty, and
  the next change overwrote every server and agent in it.
- Stored data written by a different version is refused with a message, instead
  of being misread.
- `holm add agent` works where no OS keyring is available, such as headless
  Linux, where it failed with "No recommended backend was available".
- The installer keeps the daemon stopped for the whole install, so it cannot
  restart on the new binary before the stored data is ready.

### Security

- Grants are tied to permanent ids instead of names. A server or agent removed and
  added again under the same name starts with no grants; removing a server used
  to leave its grants in place for whatever took the name next.

## [0.1.1] - 2026-08-29

### Added

- `--env KEY=VALUE` on `holm add server` — pass environment variables (config or
  secrets like a database connection string) to a stdio server. Repeatable;
  variable names are validated (the portable Kubernetes/Docker rule) and
  `holm show server` masks the values.

### Fixed

- `holm update` now replaces the running binary atomically (write + rename) and
  restarts the daemon so it picks up the new binary. It previously failed with
  "text file busy" on Linux, and on macOS the daemon could fail to come back.
- The daemon shuts down cleanly: each MCP server's client contexts are opened
  and closed on a single task, fixing an anyio "cancel scope in a different task"
  error that corrupted shutdown and could orphan a server subprocess.
- The daemon rebinds its port with `SO_REUSEADDR` (Unix) so a restart isn't
  blocked by the previous instance's `TIME_WAIT` sockets ("port already in use").
- A server that never completes its MCP handshake no longer hangs startup
  (120s connect timeout), and shutdown stops servers concurrently.
- `list` and `show` output now displays names, commands, and argument patterns
  literally instead of mangling or crashing when they contain `[` — for example a
  regex policy like `sql=re:^[a-z]+` in `holm show agent`.

### Security

- Config files are now owner-only: `~/.steerholm` is `0700`, and `config.json`
  and the per-agent policy files are `0600`. `--env` secrets, policies, and
  grants are no longer readable by other users on the machine; existing installs
  are hardened on the next run. (No-op on Windows, where per-user `AppData`
  already isolates them.)

## [0.1.0] - 2026-08-24

### Added

- Initial release. Steerholm is a control plane for the MCP servers your agents
  use: register servers behind one governed endpoint
  (`http://127.0.0.1:4767/mcp`), register agents with their own access keys, and
  grant each agent least-privilege access with per-tool and per-argument policies
  (default-deny).
- Verb-first CLI: `holm add server|agent`, `holm remove`, `holm list`,
  `holm show`, `holm grant`, `holm revoke`, and `holm rotate agent`.
- Per-user daemon on every platform — `systemd --user` (Linux), a launchd agent
  (macOS), and a logon Scheduled Task (Windows). No admin rights; it starts at
  login and restarts on failure. Lifecycle: `holm start|stop|status|serve`.
- Agents connect over Streamable HTTP with a Bearer access key. Changes to
  servers and grants take effect immediately over a loopback control plane.
- In-place self-update from GitHub releases with SHA-256 checksum verification:
  `holm update`, `holm version`, and the `holm --version` flag.
- One-line install for Linux, macOS, and Windows.

Coming from MCP Harbour? See the migration guide (Guides → Migrating from MCP
Harbour) to move your servers and agents across.
