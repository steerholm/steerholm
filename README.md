<p align="center">
  <img src="docs/logo/badge.svg" alt="Steerholm" width="480" />
</p>

<p align="center">
  An action plane for your agents, a control plane for you — your agents act on your resources from one plane, under your control and on your rules.<br/>
</p>

<p align="center">
  <a href="https://github.com/steerholm/steerholm/releases/latest"><img src="https://img.shields.io/github/v/release/steerholm/steerholm?color=darkgreen&label=version" alt="Version" /></a>
  <a href="https://docs.steerholm.ai"><img src="https://img.shields.io/badge/docs-latest-indigo" alt="Docs" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License"></a>
</p>

---

## Install

**Linux / macOS:**

```bash
curl -fsSL https://releases.steerholm.ai/download/latest/install.sh | sudo bash
```

**Windows (PowerShell as an administrator):**

```powershell
irm https://releases.steerholm.ai/download/latest/install.ps1 | iex
```

It installs the daemon as a system service that starts at boot, adds you to the `steerholm` group, and starts the daemon. No Python or package manager is required.

**Linux and Windows:** sign out and back in once so the group applies.

Then check that the daemon is running:

```bash
holm status
```

To check a release's signature before installing it, see
[A first install, checked by hand](https://docs.steerholm.ai/reference/release-signatures#a-first-install-checked-by-hand).

## Quick Start

1. Connect a resource (its MCP server), here a PostgreSQL database, with your own connection string:

```bash
holm add server db --command "uvx postgres-mcp" --env "DATABASE_URI=postgresql://user:pass@localhost/app"
```

2. Add an agent (prints its access key once):

```bash
holm add agent my-agent
```

3. Grant it scoped access: the tables of the `public` schema, and their columns, but no SQL:

```bash
holm grant my-agent db --tool "list_objects" --args "schema_name=public"
```

And let it see each table's columns:

```bash
holm grant my-agent db --tool "get_object_details" --args "schema_name=public"
```

Then configure your agent with its access key, sent as
`Authorization: Bearer <access key>`. For Claude Code, in `.mcp.json`:

```json
{
  "mcpServers": {
    "steerholm": {
      "type": "http",
      "url": "http://127.0.0.1:4767/mcp",
      "headers": {
        "Authorization": "Bearer steer_sk_..."
      }
    }
  }
}
```

If the config file is shared or committed, it's better to supply the key from an
environment variable, so it stays out of the file. Check your agent's
documentation for how.

For other agents, see [Add an agent](https://docs.steerholm.ai/guides/add-an-agent).

## How It Works

<p align="center">
  <img src="docs/images/plane.svg" alt="Agents and the MCP servers that connect resources, all on the Steerholm plane; each agent acts on a resource only by the rules granted to it." width="720" />
</p>

- **Default deny** — no grant means no access
- **Agent from its access key** — agents cannot self-assert who they are; the access key determines the agent
- **Per-agent policies** — allowlist of resources, actions, and argument constraints
- **Clear refusals** — a denied or failed tool call says why: a policy denial (`AUTHORIZATION_DENIED`) or a server that is down (`SERVER_UNAVAILABLE`)
- **Everything is recorded** — every call, allowed or denied, with the reason: `holm log` (and `holm log --follow` to watch live)

## Documentation

Read the full docs at [docs.steerholm.ai](https://docs.steerholm.ai)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and guidelines.

## Author

[Ismael Kaissy](https://github.com/15m43lk4155y)

## License

This project is licensed under the [MIT License](./LICENSE).
