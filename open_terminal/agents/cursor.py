"""Cursor ACP launch and discovery."""

from open_terminal.env import sanitized_environ

from . import acp

NAME = "Cursor"
BINARY = "agent"
COMMAND_ENV = "OPEN_TERMINAL_CURSOR_COMMAND"
API_KEY_ENV = ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN")


def arguments(options):
    return ["acp"]


async def discover(send, response, cwd):
    # With an API key or token in the agent's environment, the CLI is already
    # authenticated; the browser-based cursor_login flow can't complete headless.
    env = sanitized_environ()
    auth_method = None if any(env.get(key) for key in API_KEY_ENV) else "cursor_login"
    return await acp.discover(send, response, cwd, auth_method=auth_method)
