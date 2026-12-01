"""The environment a stdio MCP server starts with: the variables the MCP SDK
passes on (HOME, USER, PATH, ...; APPDATA, USERPROFILE, ... on Windows), read
fresh from the account at every start, so a server sees a tool installed or a
PATH changed since it was added. Nothing else of the daemon's environment.

Windows builds them the way it does at login, from the registry
(CreateEnvironmentBlock). Linux and macOS have no such call: what the account's
PATH holds is up to its shell's startup files (nvm, Homebrew, ~/.local/bin), so
they are read from its login shell.
"""
import os
import subprocess
from typing import Dict

import anyio
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS

from .childenv import child_env

# A login shell whose startup files hang (a prompt waiting for input, a network
# mount) would hold up every server start.
SHELL_TIMEOUT = 10.0
_MARKER = "__STEERHOLM_ENV__"


class AccountEnvError(RuntimeError):
    pass


async def account_env() -> Dict[str, str]:
    """This account's values of the SDK's variables, as they are now."""
    read = _from_environment_block if os.name == "nt" else _from_login_shell
    env = await anyio.to_thread.run_sync(read)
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


def _from_login_shell() -> Dict[str, str]:
    import pwd
    shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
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
            env=child_env({"STEERHOLM_RESOLVING_ENVIRONMENT": "1"}),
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
