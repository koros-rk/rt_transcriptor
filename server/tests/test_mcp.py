"""MCP (docs/design/mcp.md): only people's agents that logged in with the bot's account. There is no
local or admin MCP: a client without a login gets nothing (the login itself: test_oauth.py)."""
import asyncio

from mcp import Client

from rt_server import mcp_tools

TOOLS = {"whoami", "platform_info", "get_recording"}


def test_tools_are_the_persons_and_read_only():
    async def go():
        async with Client(mcp_tools.mcp) as c:
            return (await c.list_tools()).tools, c.instructions
    tools, instructions = asyncio.run(go())
    assert {t.name for t in tools} == TOOLS
    assert all(t.description and t.output_schema and t.annotations.read_only_hint for t in tools)
    assert not [t.name for t in tools if "ctx" in t.input_schema.get("properties", {})]
    assert "short code" in instructions


def test_no_login_no_answer():
    """An in-process client carries no person: every tool refuses (no local admin any more)."""
    async def go():
        async with Client(mcp_tools.mcp) as c:
            return [await c.call_tool(t, {"code": "K7Q2MX"} if t == "get_recording" else {}) for t in sorted(TOOLS)]
    for r in asyncio.run(go()):
        assert r.is_error and "HTTP 401: not logged in" in r.content[0].text
