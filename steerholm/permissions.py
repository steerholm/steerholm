import logging
import re
import sys
from functools import lru_cache
from typing import Dict, Any, List, Optional
from mcp.shared.exceptions import McpError
from .models import AgentPolicy, ArgumentPolicy
from .errors import authorization_denied

logger = logging.getLogger("steerholm.permissions")


class PermissionEngine:
    def __init__(self, policy: AgentPolicy):
        self.policy = policy

    def check_permission(
        self, server_id: str, tool_name: str, arguments: Dict[str, Any] = None,
        server_name: str = None,
    ) -> bool:
        """
        Checks if the agent has permission to use the tool on the given server.
        Raises McpError with AUTHORIZATION_DENIED if denied.
        Returns True if allowed.
        """
        if server_id not in self.policy.permissions:
            raise authorization_denied(
                f"Access to server '{server_name or server_id}' denied for this agent."
            )

        allowed_tools = self.policy.permissions[server_id]

        matching = [perm for perm in allowed_tools if glob_matches(perm.name, tool_name)]
        if not matching:
            raise authorization_denied(
                f"Tool '{tool_name}' on server '{server_name or server_id}' is not allowed."
            )

        # Grants are additive: the call is allowed if any matching grant's
        # argument rules pass. If none do, the first one's denial is raised.
        first_denial = None
        for perm in matching:
            try:
                self._enforce_policies(perm.policies or [], arguments or {})
                return True
            except McpError as denial:
                first_denial = first_denial or denial
        raise first_denial

    def _enforce_policies(
        self, policies: List[ArgumentPolicy], arguments: Dict[str, Any]
    ):
        for policy in policies:
            arg_value = arguments.get(policy.arg_name)

            # An argument policy constrains its argument only when the call actually
            # provides it. A tool that doesn't take the argument is unaffected — so a
            # broad `--tool "*" --args "path=..."` does not reject tools without a
            # path. (You can't reach a resource through an argument you never passed.)
            if arg_value is None:
                continue

            if not self._match_policy(policy, str(arg_value)):
                raise authorization_denied(
                    f"Argument '{policy.arg_name}' value '{arg_value}' does not satisfy policy."
                )

    def _match_policy(self, policy: ArgumentPolicy, value: str) -> bool:
        if policy.match_type == "regex":
            try:
                return bool(re.match(policy.pattern, value))
            except re.error as e:
                _warn_unusable("regular expression", policy.pattern, str(e))
                return False  # a pattern that cannot compile matches nothing
        return glob_matches(policy.pattern, value)


@lru_cache(maxsize=128)
def _warn_unusable(kind: str, pattern: str, error: str) -> None:
    """Say once, per pattern, that a stored grant's pattern matches nothing.
    `holm grant` refuses these; one can still come from an older version."""
    logger.warning("The %s %r in a grant cannot be used (%s), so it matches "
                   "nothing. Revoke the grant and grant a corrected pattern.", kind, pattern, error)


_SEGMENT_SEPARATORS = re.compile(r"[/\\]")


_NEVER = re.compile(r"(?!)")


@lru_cache(maxsize=512)
def _glob_regex(pattern: str, windows: bool) -> "re.Pattern[str]":
    try:
        return _compile_glob(pattern, windows)
    except re.error as e:
        _warn_unusable("pattern", pattern, e.msg)
        return _NEVER  # a pattern that cannot compile matches nothing


def glob_error(pattern: str) -> Optional[str]:
    """Why `pattern` cannot be used as a glob, or None if it can."""
    try:
        _compile_glob(pattern, sys.platform == "win32")
    except re.error as e:
        return e.msg   # its position is in the translated regex, not the pattern
    return None


def _compile_glob(pattern: str, windows: bool) -> "re.Pattern[str]":
    """`*` and `?` within one level, `**` across levels, `[...]` a class.

    fnmatch was used here, and its `*` crosses `/`: `/srv/*` allowed
    `/srv/a/b`, where the policy format promises one level.
    """
    sep = r"[/\\]" if windows else "/"
    not_sep = r"[^/\\]" if windows else "[^/]"
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append(not_sep + "*")
            i += 1
        elif pattern[i] == "?":
            out.append(not_sep)
            i += 1
        elif pattern[i] == "[" and _class_end(pattern, i) is not None:
            end = _class_end(pattern, i)
            body = pattern[i + 1:end]
            negate = body.startswith("!")
            if negate:
                body = body[1:]
            # Everything literal but range dashes — as fnmatch has it, `^` is not
            # negation (`!` is) and `&&`/`~~`/`||` are not set operations.
            chars = "".join(c if c == "-" else re.escape(c) for c in body)
            # A trailing `-` is literal; escaped, it cannot form a range with
            # the separators a negated class appends (`[!a-]` as `[^a-/]`).
            if chars.endswith("-"):
                chars = chars[:-1] + r"\-"
            # A negated class never matches a separator, or `[!a]` could step
            # across a level the way `*` used to.
            out.append(f"[^{chars}/\\\\]" if negate and windows
                       else f"[^{chars}/]" if negate else f"[{chars}]")
            i = end + 1
        elif windows and pattern[i] in "/\\":
            out.append(sep)
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL | (re.IGNORECASE if windows else 0))


def _class_end(pattern: str, start: int):
    """Index of the `]` closing the class opened at `start`, or None.

    As fnmatch reads it: a `]` right after `[` or `[!` is part of the class.
    Unclosed, the `[` is a literal character.
    """
    j = start + 1
    if j < len(pattern) and pattern[j] == "!":
        j += 1
    if j < len(pattern) and pattern[j] == "]":
        j += 1
    end = pattern.find("]", j)
    return end if end != -1 else None


def glob_matches(pattern: str, value: str) -> bool:
    """Whether `value` satisfies a glob argument policy.

    A value with a `..` segment never does, unless the pattern has one itself:
    `/srv/../etc/passwd` matched `/srv/*` and `/srv/**` both, so a path policy
    could be walked out of. On Windows, as fnmatch did there, `/` and `\\` are
    the same separator and case is ignored.
    """
    windows = sys.platform == "win32"
    if ".." in _SEGMENT_SEPARATORS.split(value) and ".." not in _SEGMENT_SEPARATORS.split(pattern):
        return False
    return bool(_glob_regex(pattern, windows).match(value))
