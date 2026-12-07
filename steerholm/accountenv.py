"""The environment a stdio MCP server starts with: the variables the MCP SDK
passes on (HOME, USER, PATH, ...; APPDATA, USERPROFILE, ... on Windows), read
fresh from the account at every start, so a server sees a tool installed or a
PATH changed since it was added. Nothing else of the daemon's environment.

Windows builds them the way it does at login, from the registry
(CreateEnvironmentBlock). Linux and macOS have no such call: what the account's
PATH holds is up to its shell's startup files (nvm, Homebrew, ~/.local/bin), so
they are read from its login shell — run as that account when it is another
one (the spawner, starting a server as its owner).
"""
import os
import subprocess
import sys
from typing import Any, Dict, Optional

import anyio
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS

from .childenv import child_env

# A login shell whose startup files hang (a prompt waiting for input, a network
# mount) would hold up every server start.
SHELL_TIMEOUT = 10.0
_MARKER = "__STEERHOLM_ENV__"
# What a shell started for another account begins with, as a login would give
# it: its startup files build the rest.
_LOGIN_PATH = ("/usr/bin:/bin:/usr/sbin:/sbin" if sys.platform == "darwin"
               else "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")


class AccountEnvError(RuntimeError):
    pass


async def account_env(account: Optional[Any] = None) -> Dict[str, str]:
    """An account's values of the SDK's variables, as they are now: this
    process's account, or `account` (a `pwd` entry; Linux and macOS)."""
    if os.name == "nt":
        env = await anyio.to_thread.run_sync(_from_environment_block)
    else:
        env = await anyio.to_thread.run_sync(_from_login_shell, account)
    return {k: v for k, v in env.items()
            if k in DEFAULT_INHERITED_ENV_VARS and not v.startswith("()")}


def _from_environment_block() -> Dict[str, str]:
    import win32api
    import win32con
    import win32profile
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                           win32con.TOKEN_QUERY | win32con.TOKEN_DUPLICATE)
    try:
        block = win32profile.CreateEnvironmentBlock(token, False)
    finally:
        token.Close()
    return {k.upper(): v for k, v in block.items()}


def _from_login_shell(account: Optional[Any] = None) -> Dict[str, str]:
    import pwd
    own = account is None or account.pw_uid == os.getuid()
    account = account or pwd.getpwuid(os.getuid())
    shell = account.pw_shell or "/bin/sh"
    if own:
        # This process's own session environment is the account's.
        base, as_account = child_env(), {}
    else:
        name = account.pw_name
        base = {"HOME": account.pw_dir, "USER": name, "LOGNAME": name, "SHELL": shell,
                "PATH": _LOGIN_PATH}
        as_account = run_as(account)
    # Interactive as well as login: nvm and the like are set up in ~/.bashrc or
    # ~/.zshrc, which only an interactive shell reads. csh and tcsh take -l only
    # as their sole flag; interactive alone reads their ~/.cshrc. The same flags
    # VS Code uses. The marker separates the environment from anything the
    # startup files print.
    flags = ["-i"] if os.path.basename(shell) in ("csh", "tcsh") else ["-l", "-i"]
    try:
        result = subprocess.run(
            [shell, *flags, "-c", f"echo {_MARKER}; /usr/bin/env"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=SHELL_TIMEOUT,
            # Set while it reads, so a startup file can skip what must not run
            # here — `exec tmux` would replace the shell before it reports.
            env={**base, "STEERHOLM_RESOLVING_ENVIRONMENT": "1"}, **as_account,
        )
    except subprocess.TimeoutExpired:
        raise AccountEnvError(
            f"Your login shell ({shell}) did not finish starting within "
            f"{SHELL_TIMEOUT:g}s, so the server's PATH could not be read. Check "
            f"what your shell's startup files wait for.") from None
    except OSError as e:
        raise AccountEnvError(f"Could not run your login shell ({shell}): {e}") from None
    # Decoded as Python decodes its own environment, so a path's bytes survive
    # whatever the locale.
    _, found, listing = os.fsdecode(result.stdout).partition(_MARKER + "\n")
    if not found:
        raise AccountEnvError(
            f"Your login shell ({shell}) exited with code {result.returncode} before "
            f"reporting its environment, so the server's PATH could not be read.")
    return dict(line.split("=", 1) for line in listing.splitlines() if "=" in line)


def run_as(account: Any) -> Dict[str, Any]:
    """`subprocess.Popen` arguments that start a process as `account` (a `pwd`
    entry), in its home directory, with its groups. Needs root."""
    groups = os.getgrouplist(account.pw_name, account.pw_gid)
    if sys.platform == "darwin":
        # macOS holds 16 groups at most (NGROUPS_MAX); more fails to start at
        # all. Groups past the 16th are not available to the server.
        groups = [account.pw_gid, *[g for g in groups if g != account.pw_gid][:15]]
    return {"user": account.pw_uid, "group": account.pw_gid, "cwd": account.pw_dir,
            "extra_groups": groups}
