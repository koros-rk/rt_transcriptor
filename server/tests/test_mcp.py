"""MCP (docs/design/mcp.md): only people's agents that logged in with the bot's account. There is no
local or admin MCP: a client without a login gets nothing (the login itself: test_oauth.py)."""
import asyncio

from mcp import Client

from rt_server import mcp_tools

TOOLS = {"whoami", "platform_info", "list_recordings", "get_recording", "wait_for_recording", "get_transcript",
         "create_upload", "retry_recording", "rerun", "cancel_recording", "delete_recording", "list_terms",
         "get_terms", "put_terms", "delete_terms", "set_default_terms"}
READ_ONLY = {"whoami", "platform_info", "list_recordings", "get_recording", "wait_for_recording", "get_transcript",
             "list_terms", "get_terms"}
DESTRUCTIVE = {"rerun", "cancel_recording", "delete_recording", "put_terms", "delete_terms"}


def test_tools_are_the_persons_and_read_only():
    async def go():
        async with Client(mcp_tools.mcp) as c:
            return (await c.list_tools()).tools, c.instructions
    tools, instructions = asyncio.run(go())
    assert {t.name for t in tools} == TOOLS
    assert all(t.description and t.output_schema for t in tools)
    assert {t.name for t in tools if t.annotations.read_only_hint} == READ_ONLY
    assert {t.name for t in tools if t.annotations.destructive_hint} == DESTRUCTIVE
    assert not [t.name for t in tools if "ctx" in t.input_schema.get("properties", {})]
    assert "short code" in instructions


def test_no_login_no_answer():
    """An in-process client carries no person: every tool refuses (no local admin any more)."""
    async def go():
        async with Client(mcp_tools.mcp) as c:
            return [await c.call_tool(t, {"code": "K7Q2MX", "name": "x", "text": "x"}) for t in sorted(TOOLS)]
    for r in asyncio.run(go()):
        assert r.is_error and "HTTP 401: not logged in" in r.content[0].text
