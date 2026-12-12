from enum import Enum
from typing import List, Dict, Optional
from pydantic import BaseModel, ConfigDict, Field


class ServerType(str, Enum):
    stdio = "stdio"
    http = "http"


class Owner(BaseModel):
    """The account that added an agent or server. A server runs as its owner."""
    id: str = Field(..., description="uid:<n> on Linux and macOS, the account's SID on Windows")
    name: str = Field(..., description="The account's name when it was recorded, for display")


class Server(BaseModel):
    name: str = Field(..., description="Unique name of the server")
    # Immutable id, minted once at creation. A name can be reused by removing and
    # re-adding a server — pointing it at a different command — so the audit log
    # records the id to tell those apart.
    # Optional: entries written before ids existed load as None.
    id: Optional[str] = Field(default=None, description="Immutable server id (minted at creation)")
    command: str = Field(default="", description="Full command to execute (stdio servers)")
    url: str = Field(default="", description="Server URL (http servers)")
    env: Dict[str, str] = Field(
        default_factory=dict, description="Environment variables"
    )
    server_type: ServerType = Field(
        default=ServerType.stdio, description="Type of MCP server connection"
    )
    owner: Optional[Owner] = Field(default=None, description="The account it runs as")


class ArgumentPolicy(BaseModel):
    """
    Defines a policy for a specific argument of a tool.
    match_type is either "glob" (default) or "regex" (prefix re: in CLI).
    """

    arg_name: str
    match_type: str = Field(default="glob", pattern="^(glob|regex)$")
    pattern: str


class ToolPermission(BaseModel):
    name: str = Field(..., description="Name of the tool (can use glob, e.g. 'read_*')")
    policies: List[ArgumentPolicy] = Field(
        default_factory=list, description="Argument-level restrictions"
    )


class AgentPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Keyed by immutable ids, not names: a name can be reused by removing and
    # re-adding, and a grant that outlived its subject must not attach to
    # whatever takes the name next.
    agent_id: str
    permissions: Dict[str, List[ToolPermission]] = Field(
        ..., description="Map of server id -> list of allowed tools"
    )


class Agent(BaseModel):
    name: str = Field(..., description="Name of the agent")
    # Immutable id, minted once at creation and kept across key rotation. Lets the
    # audit log distinguish a deleted-then-recreated name (same name, new principal).
    # Optional: entries written before ids existed load as None.
    id: Optional[str] = Field(default=None, description="Immutable agent id (minted at creation)")
    key_prefix: str = Field(..., description="First 15 chars of the access key for display")
    # bcrypt hash of the access key. A verifier, not a secret — it cannot be
    # reversed into a key — and it sits beside the `--env` values this file
    # already holds in plaintext. Optional: entries written while the hash still
    # lived in the OS keyring load as None and need `holm rotate agent`.
    key_hash: Optional[str] = Field(default=None, description="bcrypt hash of the access key")
    owner: Optional[Owner] = Field(default=None, description="The account that added it")


class AuditSettings(BaseModel):
    """Retention for the decision audit log. Both limits apply — a segment goes
    when it is past the count OR older than the age limit.

    Segment size is deliberately not settable: changing it would leave existing
    segments at the old size (honouring a new one means re-splitting the log), and
    an unwitting large value costs memory and latency on every read.
    """

    max_files: int = Field(
        default=5, description="How many log files to keep (0 = no limit)"
    )
    max_age_days: int = Field(
        default=0, description="Delete segments older than this (0 = no age limit)"
    )


class UpdateSettings(BaseModel):
    """Whether `holm` looks for new releases on its own, for everyone on this
    machine. `STEERHOLM_NO_UPDATE_CHECK` turns it off for one person."""

    check: bool = Field(default=True, description="Look for new releases once a day")


class Config(BaseModel):
    # Reject unknown keys rather than dropping them. These models are parsed from
    # files on disk, and pydantic's default would silently discard anything it did
    # not recognise — then erase it on the next save. A field written by a newer
    # Steerholm, or a typo in a hand-edited file, should be an error that names
    # the key, not invisible data loss.
    model_config = ConfigDict(extra="forbid")

    servers: Dict[str, Server] = Field(default_factory=dict)
    agents: Dict[str, Agent] = Field(default_factory=dict)
    # Absent in configs written before retention was configurable; defaults apply.
    audit: AuditSettings = Field(default_factory=AuditSettings)
    # Absent in configs written before the check could be turned off.
    updates: UpdateSettings = Field(default_factory=UpdateSettings)
