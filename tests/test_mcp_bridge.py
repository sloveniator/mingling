"""命灵通过 AstrBot MCP 调用命理能力的契约测试。"""
import json
from types import SimpleNamespace

import pytest

from mcp_bridge import (
    DEFAULT_MCP_SERVER,
    MCPUnavailable,
    MingbuMcpClient,
    build_mcp_client,
)


class FakeMcpClient:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    async def call_tool_with_reconnect(self, *, tool_name, arguments, read_timeout_seconds):
        self.calls.append((tool_name, arguments, read_timeout_seconds))
        return self.responder(tool_name, arguments)


def _tool(short_name, mcp_client, server=DEFAULT_MCP_SERVER):
    return SimpleNamespace(
        name=f"mcp__tdbyxw__{short_name}",
        origin="mcp",
        origin_name=server,
        mcp_server_name=server,
        mcp_tool=SimpleNamespace(name=short_name),
        mcp_client=mcp_client,
    )


def _context(*tools):
    manager = SimpleNamespace(func_list=list(tools))
    return SimpleNamespace(get_llm_tool_manager=lambda: manager)


def _json_result(payload):
    return SimpleNamespace(
        isError=False,
        content=[SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))],
    )


@pytest.mark.asyncio
async def test_combined_uses_cast_chart_mcp_tool():
    calls = []

    def responder(tool_name, arguments):
        calls.append((tool_name, arguments))
        return _json_result({"analysis": {"ok": True}})

    client = FakeMcpClient(responder)
    bridge = MingbuMcpClient(context=_context(_tool("cast_chart", client)))

    result = await bridge.combined({"year": 1990, "month": 5, "day": 20, "hour": 8, "gender": "female"})

    assert result == {"analysis": {"ok": True}}
    assert calls == [("cast_chart", {
        "type": "combined",
        "birth": {
            "year": 1990, "month": 5, "day": 20, "hour": 8,
            "gender": "female", "timeIndex": 4,
        },
    })]


@pytest.mark.asyncio
async def test_mcp_missing_raises_without_http_fallback():
    bridge = MingbuMcpClient(context=_context())
    with pytest.raises(MCPUnavailable):
        await bridge.combined({"year": 2000, "month": 1, "day": 1, "hour": 8, "gender": "male"})


@pytest.mark.asyncio
async def test_liuyao_uses_cast_chart_with_liuyao_payload():
    client = FakeMcpClient(lambda *_: _json_result({"chart": {"hexagram": "乾"}}))
    bridge = MingbuMcpClient(context=_context(_tool("cast_chart", client)))

    result = await bridge.liuyao("要不要换工作？", method="random")

    assert result == {"chart": {"hexagram": "乾"}}
    arguments = client.calls[0][1]
    assert arguments["type"] == "liuyao"
    assert arguments["liuyao"]["question"] == "要不要换工作？"
    assert arguments["liuyao"]["questionType"] == "general"
    assert arguments["liuyao"]["method"] == "random"


@pytest.mark.asyncio
async def test_interpret_uses_prepare_reading_then_local_llm():
    client = FakeMcpClient(lambda *_: _json_result({"framework": "事业主题"}))
    prompts = []

    async def llm(prompt, session_id=""):
        prompts.append((prompt, session_id))
        return "这是一段温和的解读。"

    bridge = MingbuMcpClient(
        context=_context(_tool("prepare_reading", client)),
        llm_caller=llm,
    )

    text = await bridge.interpret(type="combined", question="最近工作不顺", birth={"year": 1990})

    assert text == "这是一段温和的解读。"
    assert client.calls[0][0] == "prepare_reading"
    assert client.calls[0][1]["question"] == "最近工作不顺"
    assert prompts[0][1] == "mingling_interpret"


@pytest.mark.asyncio
async def test_techniques_maps_to_search_knowledge():
    client = FakeMcpClient(lambda *_: _json_result({"items": [{"title": "乾卦"}]}))
    bridge = MingbuMcpClient(context=_context(_tool("search_knowledge", client)))

    result = await bridge.techniques(type="liuyao", terms="乾卦", top=5)

    assert result["items"][0]["title"] == "乾卦"
    assert client.calls[0][1] == {"query": "乾卦", "system": "liuyao", "limit": 5}


@pytest.mark.asyncio
async def test_probe_reports_registered_tools():
    cast = FakeMcpClient(lambda *_: _json_result({}))
    bridge = MingbuMcpClient(context=_context(
        _tool("cast_chart", cast),
        _tool("prepare_reading", cast),
    ))

    report = await bridge.probe()

    assert report["ok"] is False
    assert set(report["tools"]) == {"cast_chart", "prepare_reading"}
    assert report["missing"] == ["search_knowledge"]


def test_build_mcp_client_uses_mcp_server_config():
    client = build_mcp_client({"mingbu_mcp_server": "测试命理", "mingbu_mcp_timeout": 60})
    assert isinstance(client, MingbuMcpClient)
    assert client.server_name == "测试命理"
    assert client.mcp_timeout == 60


def test_build_mcp_client_uses_default_server():
    client = build_mcp_client({})
    assert isinstance(client, MingbuMcpClient)
    assert client.server_name == DEFAULT_MCP_SERVER
    assert client.mcp_timeout == 30
