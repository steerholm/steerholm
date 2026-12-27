import os
import re
import sys
import json
import logging
from contextlib import contextmanager
import secrets
import string
from pathlib import Path
from typing import Optional, List, Tuple
import bcrypt
from pydantic import ValidationError
from .models import (
    AuditSettings, Config, Server, Agent, AgentPolicy, ToolPermission,
    ArgumentPolicy, Owner, ServerType,
)
from .files import read_text, restrict, write_atomic
from .permissions import glob_error

logger = logging.getLogger("steerholm.config")


def _first_user_uid() -> int:
    """The lowest uid a person's account gets: the system's own setting on
    Linux (UID_MIN in /etc/login.defs, what useradd uses), macOS's 500."""
    if sys.platform == "darwin":
        return 500
    try:
        for line in Path("/etc/login.defs").read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "UID_MIN":
                return int(parts[1])
    except (OSError, ValueError):
        pass
    return 1000


# Below this, an account is the system's own, never a person's.
FIRST_USER_UID = _first_user_uid()


def service_sid(name: str) -> str:
    """The SID of a Windows service's virtual account, NT SERVICE\\<name>:
    Windows derives it from the name (S-1-5-80, then the SHA-1 of the name in
    upper case, UTF-16LE, as five numbers), so it is known before the service
    exists."""
    import hashlib
    import struct
    digest = hashlib.sha1(name.upper().encode("utf-16-le")).digest()
    return "S-1-5-80-" + "-".join(str(n) for n in struct.unpack("<5I", digest))


# The system install's daemon service on Windows, and the account it runs as:
# its own virtual account, which no other service shares.
DAEMON_SERVICE = "Steerholm"
DAEMON_SID = service_sid(DAEMON_SERVICE)


def own_identity() -> str:
    """The account this process runs as: `uid:<n>`, or on Windows its SID."""
    if os.name != "nt":
        return f"uid:{os.geteuid()}"
    import win32api
    import win32con
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    return win32security.ConvertSidToStringSid(sid)


def is_steerholm_service(identity: str) -> bool:
    """Whether an account is the one the system install runs the daemon as.
    A daemon run as it is the system install's: the system store, and the
    privileged spawner. Anyone else — a person, root, a container's app user —
    runs a daemon of their own.

    On Linux and macOS: the account that owns the system store, which the
    installer creates for it — no name, no uid range to guess from, and on a
    machine without the system install there is no store. On Windows: the
    daemon service's virtual account."""
    if not identity.startswith("uid:"):
        return identity == DAEMON_SID
    try:
        return system_store().stat().st_uid == int(identity[4:])
    except OSError:
        return False                 # no store: not the system install


def system_store() -> Path:
    """The system install's state, which only its service account may write."""
    if sys.platform == "win32":
        return system_folder() / "state"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/Steerholm")
    return Path("/var/lib/steerholm")


def system_folder() -> Path:
    """Windows: the system install's folder, SYSTEM's and Administrators'
    (the daemon may read it), holding the store, the logs and the environment
    file."""
    return Path(os.environ.get("PROGRAMDATA") or r"C:\ProgramData") / "Steerholm"


def system_runtime() -> Path:
    """The system install's sockets on Linux and macOS: the spawner's, and the
    admin channel its daemon serves."""
    return Path("/var/run/steerholm" if sys.platform == "darwin" else "/run/steerholm")


def system_logs() -> Path:
    """The system install's logs on macOS and Windows, which no journal keeps:
    the daemon's and the spawner's, each rotated by itself."""
    if sys.platform == "win32":
        return system_folder() / "logs"
    return Path("/Library/Logs/Steerholm")


def _get_config_dir() -> Path:
    """Where the state is: STEERHOLM_CONFIG_DIR when set (a separate daemon for
    testing); the system store for the system install's daemon; the account's
    own folder otherwise."""
    override = os.environ.get("STEERHOLM_CONFIG_DIR")
    if override:
        return Path(override)
    if is_steerholm_service(own_identity()):
        return system_store()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "steerholm"
    return Path.home() / ".steerholm"


CONFIG_DIR = _get_config_dir()
CONFIG_FILE = CONFIG_DIR / "config.json"
POLICIES_DIR = CONFIG_DIR / "policies"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4767

# Env var name rule shared by Kubernetes and Docker's build/Compose layer:
# letters, digits, '_', '-', '.', not starting with a digit. Every name it
# accepts is valid on every OS we support, so a config stays portable.
_ENV_KEY_RE = re.compile(r"[-._a-zA-Z][-._a-zA-Z0-9]*")


# Names end up as path segments (policies/<agent id>.json) and as audit-log
# identifiers, so they have to be inert in both. Letters, digits, '_', '-', '.',
# starting with a letter or '_' — the same shape as the env-var rule, and it
# excludes the separators and '..' that would let a name escape its directory.
_NAME_RE = re.compile(r"[_a-zA-Z][-._a-zA-Z0-9]*")
_ID_PREFIXES = ("agt_", "srv_")


def validate_entity_name(kind: str, name: str) -> None:
    """Reject agent/server names that are unsafe as a filename or ambiguous with
    an id.

    Two hazards. A name containing a path separator or '..' can escape the
    policies directory wherever a name is still used to build a path. A name
    shaped like an id ('agt_<hex>') can collide with another entity's real id,
    which would let one principal's policy file be mistaken for another's.
    """
    if not name:
        raise ValueError(f"{kind} name cannot be empty.")
    if not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid {kind.lower()} name {name!r}: names must consist of letters, "
            "digits, '_', '-', or '.', and must start with a letter or '_'."
        )
    # Case-folded: macOS and Windows filesystems are case-insensitive, so
    # `AGT_<hex>` would resolve to the same policy file as a real `agt_<hex>` id.
    if name.lower().startswith(_ID_PREFIXES):
        raise ValueError(
            f"Invalid {kind.lower()} name {name!r}: {'/'.join(_ID_PREFIXES)} is "
            "reserved for ids, which must not be confusable with names."
        )


def _new_server_id() -> str:
    """Mint an immutable server id, set once at creation, so the audit log can
    tell a re-added name apart from the server it replaced."""
    return "srv_" + secrets.token_hex(8)


def _new_agent_id() -> str:
    """Mint an immutable agent id, set once at creation and kept across key
    rotation, so the audit log can tell a deleted-then-recreated name apart from
    the original (same name, different principal)."""
    return "agt_" + secrets.token_hex(8)


def validate_env_key(key: str) -> None:
    """Reject env var names that aren't portable across platforms.

    Uses the same rule as Kubernetes and Docker's build/Compose layer — a name is
    letters, digits, '_', '-', or '.', and must not start with a digit — so every
    accepted name is valid on every supported OS. It rejects platform-specific
    oddities (spaces, parentheses, '+', '#', ...) that one OS might tolerate but
    that break portability and shell/tooling use. Since the daemon already inherits
    its full environment, '--env' only declares app config and secrets, which use
    conventional names, so this costs nothing in practice.
    """
    if not key:
        raise ValueError("Environment variable name cannot be empty.")
    if not _ENV_KEY_RE.fullmatch(key):
        raise ValueError(
            f"Invalid environment variable name {key!r}: names must consist of "
            "letters, digits, '_', '-', or '.', and must not start with a digit."
        )


class UnusableStateError(Exception):
    """The on-disk state cannot be used as it stands, so Steerholm refuses to.

    The base for every such case, so the daemon catches one thing and any later
    case reaches it without being edited. Every subclass is something a restart
    cannot fix: the daemon stays up and gives the reason to every command
    (gateway.run_daemon) rather than exit and be restarted.
    """


class SchemaError(UnusableStateError):
    """The on-disk state is a schema this build cannot safely read or write."""


class ConfigError(UnusableStateError):
    """config.json exists but cannot be loaded.

    Distinct from the file being ABSENT, which is a fresh install and loads as
    an empty configuration. Collapsing the two is how a typo lost data: the
    load failed, an empty config stood in for the real one, and the next write
    saved it over every server and agent the file held.
    """




def daemon_log_hint() -> str:
    """Where to read the daemon's own account of why it stopped."""
    from .machine import services
    system = services()
    return system.LOG_HINT if system else str(CONFIG_DIR / "daemon.log")


def _describe_load_failure(e: Exception) -> str:
    """Say what is wrong with config.json in one line.

    A validation error is rendered as `field: problem` rather than pydantic's
    multi-line report, so an unrecognised key reads as `serverz: Extra inputs
    are not permitted` instead of a block with a documentation URL in it.
    """
    if isinstance(e, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'top level'}: {err['msg']}"
            for err in e.errors()
        )
    return str(e)


class ConfigManager:
    def __init__(self):
        self._ensure_dirs()
        self._stamp_if_new()
        # Recorded, not raised: the CLI builds a manager at import, so raising
        # here would take down every command — including `holm status` and
        # `holm version`, the ones a user reaches for when the state is wrong.
        # It is raised when something reads `config` instead.
        self._load()

    @property
    def config(self) -> Config:
        """The loaded configuration. Raises ConfigError if it did not load.

        There is deliberately no stand-in. Anything handed a substitute would
        act on it as though it were the user's configuration — saving it over
        the real file, or reconciling against it and stopping every server.
        """
        self.verify_loaded()
        return self._config

    @staticmethod
    def _stamp_if_new() -> None:
        """Mark brand-new state as current. It has nothing to bring forward.

        Without this the first `holm add server` would write a config with no
        version marker, and every later command would read it as schema 0 and
        refuse to run.
        """
        from . import migrations

        store = migrations.MigrationStore(CONFIG_DIR)
        if store.version_file.exists():
            return
        if CONFIG_FILE.exists() or store.policy_files():
            # There is state here, and no marker, so it predates versioning and
            # needs migrating. Stamping it current would skip that permanently
            # and leave every policy unreadable. Policies count on their own:
            # a crash between the config and policy renames can leave exactly
            # that shape, and it is the one case this must not mistake for new.
            return
        store.version = migrations.CURRENT_VERSION

    @staticmethod
    def verify_schema() -> None:
        """Refuse to run against state this build does not understand.

        Verifies; never migrates — the daemon upgrades the data when it starts.
        Deliberately not called from `__init__`: the CLI builds a manager at
        import, so refusing there would take down `holm status` and `holm start`
        along with everything else. Callers invoke it once, before the config is
        used.
        """
        from . import migrations

        store = migrations.MigrationStore(CONFIG_DIR)
        if not CONFIG_FILE.exists() and not store.policy_files() \
                and not store.version_file.exists():
            return                      # genuinely empty: nothing to be behind
        try:
            version = migrations.resolve_version(store)
        except migrations.store.StateError as e:
            raise SchemaError(str(e)) from e
        if version == migrations.CURRENT_VERSION:
            return
        if version > migrations.CURRENT_VERSION:
            raise SchemaError(
                f"{CONFIG_DIR} is schema v{version}; this build of Steerholm "
                f"understands v{migrations.CURRENT_VERSION}. Upgrade Steerholm."
            )
        raise SchemaError(
            f"{CONFIG_DIR} is schema v{version}, from an earlier version of "
            f"Steerholm; this build uses v{migrations.CURRENT_VERSION}. The daemon "
            "upgrades it when it starts: run `holm start` (`holm serve` for a daemon "
            "of your own). If the daemon does not "
            f"come up, its log says why: {daemon_log_hint()}."
        )

    def _ensure_dirs(self):
        # The config holds server secrets (--env), agent policies, and grants, so
        # keep it owner-only. Re-applying on every run hardens a pre-existing
        # install (e.g. a v0.1.0 config created world-readable) the first time the
        # updated binary runs — the daemon restart on update triggers this — and
        # covers both the dirs and any files already on disk.
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        POLICIES_DIR.mkdir(parents=True, exist_ok=True)
        restrict(CONFIG_DIR, 0o700)
        restrict(POLICIES_DIR, 0o700)
        if CONFIG_FILE.exists():
            restrict(CONFIG_FILE, 0o600)
        for policy in POLICIES_DIR.glob("*.json"):
            restrict(policy, 0o600)

    def _load_config(self) -> Config:
        """Load config.json. Absent loads as empty; present but broken raises.

        ValueError covers malformed JSON, undecodable bytes and a failed
        validation — including a key the models do not recognise; TypeError
        covers valid JSON that is not an object; OSError covers a file that
        exists but cannot be read.
        """
        if not CONFIG_FILE.exists():
            return Config()
        try:
            return Config(**json.loads(read_text(CONFIG_FILE)))
        except (ValueError, TypeError, OSError) as e:
            raise ConfigError(
                f"{CONFIG_FILE} cannot be loaded — {_describe_load_failure(e)}. "
                "Steerholm will not carry on with an empty configuration in its "
                "place: the next change would save that over every server and "
                "agent in the file. Fix it, or move it aside to start fresh."
            ) from e

    def _load(self) -> None:
        """Load config.json, or record why it would not load."""
        try:
            self._config, self._load_error = self._load_config(), None
        except ConfigError as e:
            self._config, self._load_error = None, e

    def verify_loaded(self) -> None:
        """Raise the ConfigError from the last load, if there was one."""
        if self._load_error is not None:
            raise self._load_error

    @contextmanager
    def _change(self):
        """Change a copy of the configuration; it replaces the loaded one only
        once it is saved. The daemon holds the configuration in memory and is
        the only writer, so a save that fails — a full disk — must leave its
        copy as it was, not carry a change the file never got."""
        draft = self.config.model_copy(deep=True)
        yield draft
        write_atomic(CONFIG_FILE, draft.model_dump_json(indent=2))
        self._config = draft

    def reload(self):
        before = self._load_error
        self._load()
        # Report the transitions only, not every failed load.
        if self._load_error is not None and str(self._load_error) != str(before):
            logger.error("%s Denying every request until it loads.", self._load_error)
        elif before is not None and self._load_error is None:
            logger.info("%s loads again.", CONFIG_FILE)

    # --- Server Management ---
    def add_server(self, name: str, command: str = None, url: str = None,
                   env: dict = None, owner: Optional[Owner] = None) -> Server:
        """Add a server. Provide command (stdio) or url (http), not both."""
        validate_entity_name("Server", name)
        if name in self.config.servers:
            raise ValueError(f"Server '{name}' already exists.")
        if command and url:
            raise ValueError("Provide command or url, not both.")
        if not command and not url:
            raise ValueError("Provide command (stdio) or url (http).")
        if env and url:
            raise ValueError(
                "Environment variables apply to stdio servers (--command), "
                "not remote (--url) servers."
            )
        for key in (env or {}):
            validate_env_key(key)

        if command:
            server = Server(name=name, id=_new_server_id(), command=command,
                            env=env or {}, server_type=ServerType.stdio, owner=owner)
        else:
            server = Server(name=name, id=_new_server_id(), url=url,
                            server_type=ServerType.http, owner=owner)

        with self._change() as config:
            config.servers[name] = server
        return server

    def modify_server(self, name: str, command: str = None, url: str = None,
                      env: dict = None, unset: List[str] = None) -> Server:
        """Change an existing server in place, keeping its id and its grants.

        Only the fields given are changed; `env` merges into what is already
        there and `unset` removes keys. Switching transport clears the state that
        belongs to the old one — a URL has no launch command or environment.
        """
        if name not in self.config.servers:
            raise ValueError(f"Server '{name}' not found.")
        if command and url:
            raise ValueError("Provide command or url, not both.")
        if url and (env or unset):
            raise ValueError(
                "Environment variables apply to stdio servers (--command), "
                "not remote (--url) servers."
            )
        existing = self.config.servers[name]
        if url is None and (env or unset) and existing.server_type == ServerType.http:
            raise ValueError(
                "Environment variables apply to stdio servers (--command), "
                f"and '{name}' is a remote (--url) server."
            )

        merged = dict(existing.env)
        for key in (unset or []):
            merged.pop(key, None)
        for key, value in (env or {}).items():
            validate_env_key(key)
            merged[key] = value

        # A change keeps the owner: it is who the server runs as, not who
        # changed it last.
        if url is not None:                      # -> remote; stdio state goes away
            server = Server(name=name, id=existing.id, url=url,
                            server_type=ServerType.http, owner=existing.owner)
        elif command is not None:                # -> stdio (or a new command)
            server = Server(name=name, id=existing.id, command=command,
                            env=merged, server_type=ServerType.stdio, owner=existing.owner)
        else:                                    # env-only change, transport kept
            server = Server(name=name, id=existing.id, command=existing.command,
                            url=existing.url, env=merged,
                            server_type=existing.server_type, owner=existing.owner)

        with self._change() as config:
            config.servers[name] = server
        return server

    # --- Audit log retention ---
    def audit_kwargs(self) -> dict:
        """The audit settings as EventLog constructor/configure arguments.
        Segment size is fixed (see AuditSettings), so it is not included."""
        audit = self.config.audit
        return {
            "max_files": audit.max_files,
            "max_age_days": audit.max_age_days,
        }

    def set_audit_settings(self, max_files: int = None,
                           max_age_days: int = None) -> AuditSettings:
        """Update audit-log retention. Only the values given are changed."""
        if max_files is not None and max_files < 0:
            raise ValueError("Maximum files cannot be negative (0 = no limit).")
        if max_age_days is not None and max_age_days < 0:
            raise ValueError("Maximum age cannot be negative (0 = no limit).")
        with self._change() as config:
            if max_files is not None:
                config.audit.max_files = max_files
            if max_age_days is not None:
                config.audit.max_age_days = max_age_days
        return self.config.audit

    def set_update_check(self, check: bool) -> None:
        with self._change() as config:
            config.updates.check = check

    def remove_server(self, name: str) -> Tuple[List[str], List[str]]:
        """Remove a server and every grant on it. Returns the agents whose grants
        were revoked, and the agents whose policy could not be read to check.

        Grants are cascaded for the same reason removing an agent deletes its
        policy: a name can be reused, so a grant that outlived its server would
        silently attach to whatever is added under that name next.
        """
        if name not in self.config.servers:
            raise ValueError(f"Server '{name}' not found.")
        server_id = self._server_id(name)
        holders, unreadable = [], []
        for agent_name in list(self.config.agents):
            try:
                policy = self._policy_for_change(agent_name)
            except ValueError:
                unreadable.append(agent_name)
                continue
            if policy and server_id in policy.permissions:
                holders.append((agent_name, policy))
        # An unreadable policy is skipped, not a reason to refuse: grants point at
        # the server's id, which is never reused, so any grant it holds on this
        # server can apply to nothing once the server is gone.
        #
        # Grants first, the server last: a failure part-way leaves the server in
        # place, and running the command again finishes the agents still left.
        for agent_name, policy in holders:
            del policy.permissions[server_id]
            self.save_policy(agent_name, policy)
        with self._change() as config:
            del config.servers[name]
        return [agent_name for agent_name, _ in holders], unreadable

    def agents_with_grants(self, server_name: str) -> List[str]:
        """Agents holding any grant on a server, so a change can say who it affects."""
        server_id = self._server_id(server_name)
        if server_id is None:
            return []
        names = []
        for agent_name in self.config.agents:
            policy = self.load_policy(agent_name)
            if policy and server_id in policy.permissions:
                names.append(agent_name)
        return names

    def get_server(self, name: str) -> Optional[Server]:
        return self.config.servers.get(name)

    def list_servers(self) -> List[Server]:
        return list(self.config.servers.values())

    # --- Agent Management ---
    def _generate_access_key(self) -> Tuple[str, str]:
        """Mint a fresh access key. Returns (raw key, bcrypt hash).

        The raw key is returned once, at creation or rotation, and never
        stored; only the hash is kept.
        """
        alphabet = string.ascii_letters + string.digits
        token = "".join(secrets.choice(alphabet) for _ in range(32))
        access_key = f"steer_sk_{token}"
        return access_key, bcrypt.hashpw(access_key.encode(), bcrypt.gensalt()).decode()

    def add_agent(self, name: str, owner: Optional[Owner] = None) -> str:
        """Create an agent and generate its access key.
        Returns the key. Only available at creation time; only a hash is kept."""
        validate_entity_name("Agent", name)
        if name in self.config.agents:
            raise ValueError(f"Agent '{name}' already exists.")
        access_key, key_hash = self._generate_access_key()
        with self._change() as config:
            config.agents[name] = Agent(
                name=name, id=_new_agent_id(), key_prefix=access_key[:15] + "...",
                key_hash=key_hash, owner=owner,
            )
        return access_key

    def rotate_agent_key(self, name: str) -> str:
        """Generate a new access key for an existing agent, keeping its grants.
        Returns the new key; the old one stops working immediately."""
        if name not in self.config.agents:
            raise ValueError(f"Agent '{name}' not found.")
        access_key, key_hash = self._generate_access_key()
        # Rotation is a new credential for the same principal — keep the id (and a
        # legacy agent's absent id stays absent; it's minted only at creation).
        with self._change() as config:
            config.agents[name] = Agent(
                name=name, id=config.agents[name].id,
                key_prefix=access_key[:15] + "...", key_hash=key_hash,
                owner=config.agents[name].owner,
            )
        return access_key

    def get_agent(self, name: str) -> Optional[Agent]:
        return self.config.agents.get(name)

    def remove_agent(self, name: str):
        """Remove an agent and its policy. The key hash goes with the entry."""
        if name not in self.config.agents:
            raise ValueError(f"Agent '{name}' not found.")
        stale = []
        try:
            stale.append(self.policy_path_for(name))
        except ValueError:
            pass          # no id: nothing id-keyed to remove
        # A policy file left over from the name-keyed layout would otherwise
        # be grafted onto whoever next takes this name. Only follow the name
        # when it is safe to build a path from.
        try:
            validate_entity_name("Agent", name)
        except ValueError:
            logger.warning(
                "Not removing a name-keyed policy for %r: the name is not "
                "safe to use as a filename.", name,
            )
        else:
            stale.append(POLICIES_DIR / f"{name}.json")

        with self._change() as config:
            del config.agents[name]
        for policy_path in stale:
            if policy_path.exists():
                try:
                    policy_path.unlink()
                except OSError:
                    pass

    def list_agents(self) -> list:
        return list(self.config.agents.values())

    # --- Policy Management ---
    def _agent_id(self, agent_name: str) -> Optional[str]:
        agent = self.config.agents.get(agent_name)
        return agent.id if agent else None

    def _server_id(self, server_name: str) -> Optional[str]:
        server = self.config.servers.get(server_name)
        return server.id if server else None

    def policy_path_for(self, agent_name: str) -> Path:
        """Where this agent's policy lives, resolved from the config.

        Always from the config's id, never from an `agent_id` read out of a
        policy file: if the two disagree, a write keyed on the file's own field
        would land somewhere else and silently leave the real grant in place.
        """
        agent_id = self._agent_id(agent_name)
        if agent_id is None:
            raise ValueError(f"Agent '{agent_name}' not found.")
        return POLICIES_DIR / f"{agent_id}.json"

    def create_policy(self, agent_name: str) -> AgentPolicy:
        agent_id = self._agent_id(agent_name)
        if agent_id is None:
            if agent_name in self.config.agents:
                raise ValueError(
                    f"Agent '{agent_name}' has no id, so it cannot hold grants. "
                    f"Remove and re-add it with 'holm add agent {agent_name}'."
                )
            raise ValueError(f"Agent '{agent_name}' not found.")
        policy = AgentPolicy(agent_id=agent_id, permissions={})
        self.save_policy(agent_name, policy)
        return policy

    def save_policy(self, agent_name: str, policy: AgentPolicy):
        """Persist a policy. Takes the agent NAME so the path comes from the
        config rather than from the document being written."""
        write_atomic(self.policy_path_for(agent_name), policy.model_dump_json(indent=2))

    def grant_permission(self, agent_name: str, server_name: str,
                         tool: str = "*", arg_policies: List[str] = None):
        """Grant a tool permission to an agent on a server.
        arg_policies: list of 'arg=pattern' or 'arg=re:pattern' strings."""
        if agent_name not in self.config.agents:
            raise ValueError(f"Agent '{agent_name}' not found.")
        server_id = self._server_id(server_name)
        if server_id is None:
            # A grant records the server's id, so there is nothing to point at.
            raise ValueError(
                f"Server '{server_name}' not found. Add it first with "
                f"'holm add server {server_name}'."
            )
        if error := glob_error(tool):
            raise ValueError(f"Invalid tool pattern '{tool}': {error}.")
        policies = []
        for arg_str in (arg_policies or []):
            if "=" not in arg_str:
                raise ValueError(f"Invalid argument policy format: '{arg_str}'. Use arg=pattern or arg=re:pattern")
            key, pattern = arg_str.split("=", 1)
            if pattern.startswith("re:"):
                match_type = "regex"
                pattern = pattern[3:]
                try:
                    re.compile(pattern)
                except re.error as e:
                    raise ValueError(f"Invalid regular expression in '{arg_str}': {e}.") from None
            else:
                match_type = "glob"
                if error := glob_error(pattern):
                    raise ValueError(f"Invalid pattern in '{arg_str}': {error}.")
            policies.append(ArgumentPolicy(arg_name=key, match_type=match_type, pattern=pattern))

        policy = self._policy_for_change(agent_name) or self.create_policy(agent_name)

        if server_id not in policy.permissions:
            policy.permissions[server_id] = []

        policy.permissions[server_id].append(ToolPermission(name=tool, policies=policies))
        self.save_policy(agent_name, policy)

    def revoke_permission(self, agent_name: str, server_name: str,
                          tool: str = None) -> bool:
        """Remove access an agent has to a server. With `tool`, drop only grants
        whose tool pattern matches it exactly; without, drop the whole server.
        Returns True if anything was removed."""
        if agent_name not in self.config.agents:
            raise ValueError(f"Agent '{agent_name}' not found.")
        policy = self._policy_for_change(agent_name)
        if not policy:
            return False
        server_id = self._server_id(server_name)
        if server_id is None and server_name in policy.permissions:
            # The server is gone but its grant outlived the cascade. `holm show
            # agent` prints such a grant as a raw id, so accept that id here —
            # otherwise it names something no command can address.
            server_id = server_name
        if server_id is None or server_id not in policy.permissions:
            return False

        if tool is None:
            del policy.permissions[server_id]
            self.save_policy(agent_name, policy)
            return True

        remaining = [p for p in policy.permissions[server_id] if p.name != tool]
        if len(remaining) == len(policy.permissions[server_id]):
            return False  # no matching grant
        if remaining:
            policy.permissions[server_id] = remaining
        else:
            del policy.permissions[server_id]  # last grant for the server
        self.save_policy(agent_name, policy)
        return True

    def _policy_for_change(self, agent_name: str) -> Optional[AgentPolicy]:
        """The agent's policy, to change it; None when it has none yet.

        Unlike `load_policy`, a file that exists but cannot be read is an error.
        The gateway rightly reads it as "no grants" — that denies — but a change
        must not: granting would write a new policy over it and drop every other
        grant, and revoking would report nothing to revoke.
        """
        if self._agent_id(agent_name) is None:
            return None
        path = self.policy_path_for(agent_name)
        if not path.exists():
            return None
        try:
            return AgentPolicy(**json.loads(read_text(path)))
        except Exception as e:
            raise ValueError(
                f"The policy for agent '{agent_name}' ({path}) cannot be read: {e}. "
                "Fix or remove the file, then try again."
            ) from e

    def load_policy(self, agent_name: str) -> Optional[AgentPolicy]:
        if self._agent_id(agent_name) is None:
            return None
        path = self.policy_path_for(agent_name)
        if not path.exists():
            return None
        try:
            return AgentPolicy(**json.loads(read_text(path)))
        except Exception as e:
            logger.error("Could not load the policy for %r: %s", agent_name, e)
            return None
