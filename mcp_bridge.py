"""mcp_bridge.py -- 命灵通过 AstrBot MCP 调用命理能力。

命灵只通过 AstrBot 已配置的「命理」MCP server 调用命理服务。该 server
对外提供三个工具：

  - ``cast_chart``       排盘（八字/紫微/六爻/奇门/梅花/合参）
  - ``search_knowledge`` 检索命理知识库
  - ``prepare_reading``  生成解读框架（不调用远端 LLM）

本模块把这三个 MCP 工具包装成命理客户端的方法签名，业务模块无需感知
AstrBot 工具管理器的细节。原 Mingbu HTTP API 方案已废弃、服务端接口已删除，
因此这里不保留任何 HTTP 回退。

实现上刻意不 import ``mcp`` SDK，也不依赖 AstrBot 的内部类型，只通过
AstrBot 暴露在 Star Context 上的 ``get_llm_tool_manager()`` 拿到已注册的
MCP tool，并调用其 ``mcp_client.call_tool_with_reconnect()``。这样在测试桩、
旧版 AstrBot 或 MCP 尚未加载时都能安全报错、由调用方降级。
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Awaitable, Callable, Optional

from astrbot.api import logger

DEFAULT_MCP_SERVER = "命理"
DEFAULT_MCP_TIMEOUT = 30


def _clock_to_shichen(hour: int) -> int:
    """把 0-23 钟点换成「0=子…11=亥」的时辰索引（兼容旧口径）。"""
    return ((int(hour) + 1) // 2) % 12


def _tool_short_name(tool: Any) -> str:
    """尽可能取出 MCP 工具的原始短名（cast_chart 等）。"""
    mcp_tool = getattr(tool, "mcp_tool", None)
    name = getattr(mcp_tool, "name", "") or ""
    if not name:
        resource = getattr(tool, "resource", None)
        if isinstance(resource, dict):
            name = str(resource.get("name", "") or "")
    if not name:
        name = str(getattr(tool, "name", "") or "")
    return name.rsplit("__", 1)[-1]


def _server_names(tool: Any) -> set[str]:
    names: set[str] = set()
    for attr in ("mcp_server_name", "origin_name", "origin_display_name"):
        value = getattr(tool, attr, None)
        if value:
            names.add(str(value))
    resource = getattr(tool, "resource", None)
    if isinstance(resource, dict):
        source_id = resource.get("source_id")
        if source_id:
            names.add(str(source_id))
    return names


def _extract_text(result: Any) -> str:
    """把 MCP CallToolResult 转成可读文本。"""
    parts: list[str] = []
    content = getattr(result, "content", None)
    if content is None and isinstance(result, dict):
        content = result.get("content")
    for item in content or []:
        text = getattr(item, "text", None)
        if text is None and isinstance(item, dict):
            text = item.get("text")
        if text:
            parts.append(str(text))
    if not parts and isinstance(result, str):
        parts.append(result)
    return "\n".join(parts).strip()


def _result_to_dict(result: Any) -> dict:
    text = _extract_text(result)
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"text": text}
    return parsed if isinstance(parsed, dict) else {"text": text}


class MCPUnavailable(RuntimeError):
    """AstrBot 中没有可用的目标 MCP 工具。"""


class MCPToolError(RuntimeError):
    """MCP 工具返回 isError。"""


class MingbuMcpClient:
    """通过 AstrBot MCP 工具调用命理服务的客户端。"""

    def __init__(
        self,
        *,
        context: Any = None,
        config: Optional[dict] = None,
        server_name: str = DEFAULT_MCP_SERVER,
        timeout: int = DEFAULT_MCP_TIMEOUT,
        llm_caller: Optional[Callable[..., Awaitable[str]]] = None,
    ):
        self.context = context
        self.config = dict(config or {})
        self.server_name = str(server_name or DEFAULT_MCP_SERVER)
        try:
            self.mcp_timeout = int(timeout)
        except (TypeError, ValueError):
            self.mcp_timeout = DEFAULT_MCP_TIMEOUT
        self.llm_caller = llm_caller
        self._tools: dict[str, Any] = {}

    async def close(self) -> None:
        """保留接口以兼容插件生命周期；MCP 连接由 AstrBot 统一管理。"""
        self._tools.clear()

    # ---- MCP 工具发现与调用 ----
    def _get_manager(self) -> Any:
        if self.context is None:
            return None
        getter = getattr(self.context, "get_llm_tool_manager", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception as e:  # pragma: no cover - 取决于 AstrBot 版本
            logger.debug(f"[mingling.mcp] 获取工具管理器失败: {e}")
            return None

    def _find_tool(self, short_name: str) -> Any:
        if short_name in self._tools:
            return self._tools[short_name]
        manager = self._get_manager()
        if manager is None:
            raise MCPUnavailable("AstrBot 未提供工具管理器")
        func_list = getattr(manager, "func_list", None)
        if func_list is None:
            get_tools = getattr(manager, "get_tools", None)
            func_list = get_tools() if callable(get_tools) else None
        for tool in func_list or []:
            if _tool_short_name(tool) != short_name:
                continue
            is_mcp = (
                getattr(tool, "origin", "") == "mcp"
                or str(getattr(tool, "name", "")).startswith("mcp__")
                or getattr(tool, "mcp_client", None) is not None
            )
            if not is_mcp:
                continue
            servers = _server_names(tool)
            if servers and self.server_name not in servers:
                continue
            self._tools[short_name] = tool
            return tool
        raise MCPUnavailable(f"未找到 MCP 工具: {short_name}（服务 {self.server_name}）")

    async def _call_tool(self, short_name: str, arguments: dict) -> Any:
        tool = self._find_tool(short_name)
        mcp_client = getattr(tool, "mcp_client", None)
        if mcp_client is None or not hasattr(mcp_client, "call_tool_with_reconnect"):
            raise MCPUnavailable(f"MCP 工具 {short_name} 不支持直接调用")
        mcp_tool = getattr(tool, "mcp_tool", None)
        tool_name = getattr(mcp_tool, "name", short_name)
        try:
            result = await mcp_client.call_tool_with_reconnect(
                tool_name=tool_name,
                arguments=arguments,
                read_timeout_seconds=timedelta(seconds=self.mcp_timeout),
            )
        except Exception as e:
            raise MCPUnavailable(f"MCP 工具 {short_name} 调用失败: {e}") from e
        if bool(getattr(result, "isError", False)):
            raise MCPToolError(_extract_text(result) or f"MCP 工具 {short_name} 返回错误")
        return result

    def _reset_tools(self) -> None:
        """MCP 不可用时清缓存，避免连接恢复后仍走旧引用。"""
        self._tools.clear()

    async def probe(self) -> dict:
        """探测命理 MCP 工具是否已注册（供管理面板诊断，不产生排盘开销）。"""
        required = ("cast_chart", "search_knowledge", "prepare_reading")
        found: list[str] = []
        missing: list[str] = []
        for name in required:
            try:
                self._find_tool(name)
                found.append(name)
            except MCPUnavailable:
                missing.append(name)
        self._reset_tools()
        return {
            "ok": not missing,
            "server": self.server_name,
            "tools": found,
            "missing": missing,
        }

    async def call_tool(self, short_name: str, arguments: dict) -> Any:
        """直接调用命理 MCP 工具，返回 CallToolResult（供高级用途）。"""
        return await self._call_tool(short_name, arguments)

    async def search_knowledge(self, query: str, system: str = "all", limit: int = 8) -> dict:
        return _result_to_dict(await self._call_tool(
            "search_knowledge",
            {"query": query, "system": system, "limit": max(1, min(int(limit), 20))},
        ))

    # ---- 业务方法 ----
    @staticmethod
    def _birth_for_mcp(birth: dict) -> dict:
        """把命灵内部的 0-23 钟点出生信息转成 MCP cast_chart 口径。"""
        out = {k: v for k, v in (birth or {}).items() if v is not None}
        hour = out.get("hour")
        if hour is not None:
            try:
                hour_int = int(hour)
            except (TypeError, ValueError):
                hour_int = 0
            out["hour"] = max(0, min(23, hour_int))
        if "timeIndex" not in out and out.get("hour") is not None:
            out["timeIndex"] = _clock_to_shichen(out["hour"])
        return out

    async def _chart(self, chart_type: str, birth: dict) -> dict:
        try:
            return _result_to_dict(await self._call_tool(
                "cast_chart",
                {"type": chart_type, "birth": self._birth_for_mcp(birth)},
            ))
        except (MCPUnavailable, MCPToolError):
            self._reset_tools()
            raise

    async def bazi(self, birth: dict) -> dict:
        return await self._chart("bazi", birth)

    async def combined(self, birth: dict) -> dict:
        return await self._chart("combined", birth)

    async def liuyao(
        self,
        question: str,
        question_type: str = "general",
        *,
        method: str = "coin",
        throws: Optional[list[int]] = None,
        number: Optional[int] = None,
        date: Optional[str] = None,
        cast_label: Optional[str] = None,
        calendar_kind: Optional[str] = None,
        calendar_value: Optional[str] = None,
        lines: Optional[list[int]] = None,
        moving_positions: Optional[list[int]] = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "method": method,
            "question": question,
            "questionType": question_type,
        }
        optional = {
            "throws": throws, "number": number, "date": date,
            "castLabel": cast_label, "calendarKind": calendar_kind,
            "calendarValue": calendar_value, "lines": lines,
            "movingPositions": moving_positions,
        }
        payload.update({k: v for k, v in optional.items() if v is not None})
        try:
            return _result_to_dict(await self._call_tool(
                "cast_chart", {"type": "liuyao", "liuyao": payload},
            ))
        except (MCPUnavailable, MCPToolError):
            self._reset_tools()
            raise

    async def qimen(
        self, year: int, month: int, day: int, hour: int, minute: int = 0,
    ) -> dict:
        payload = {"year": year, "month": month, "day": day, "hour": hour, "minute": minute}
        try:
            return _result_to_dict(await self._call_tool(
                "cast_chart", {"type": "qimen", "qimen": payload},
            ))
        except (MCPUnavailable, MCPToolError):
            self._reset_tools()
            raise

    async def techniques(self, type: str = "liuyao", terms: str = "", top: int = 12) -> dict:
        system = type if type in {"bazi", "ziwei", "liuyao", "qimen", "meihua"} else "all"
        try:
            return await self.search_knowledge(terms or "命理", system=system, limit=top)
        except (MCPUnavailable, MCPToolError):
            self._reset_tools()
            raise

    async def prepare_reading(self, *, type: str = "combined", question: str = "",
                             topic: str = "free", birth: Optional[dict] = None,
                             chart: Optional[dict] = None, target_year: Optional[int] = None,
                             date: Optional[str] = None) -> dict:
        arguments: dict[str, Any] = {"type": type, "question": question or "请解读", "topic": topic}
        if birth:
            arguments["birth"] = self._birth_for_mcp(birth)
        if chart:
            arguments["chart"] = chart
        if target_year is not None:
            arguments["targetYear"] = target_year
        if date:
            arguments["date"] = date
        return _result_to_dict(await self._call_tool("prepare_reading", arguments))

    async def interpret(
        self, *, type: str = "combined", birth: Optional[dict] = None,
        chart: Optional[dict] = None, topic: str = "free",
        question: Optional[str] = None, question_type: Optional[str] = None,
        provider: Optional[str] = None, api_key: Optional[str] = None,
        base_url: Optional[str] = None, model: Optional[str] = None,
        target_year: Optional[int] = None, timeout: Optional[int] = None,
        view: Optional[str] = None, all_flow_data: Optional[dict] = None,
        enable_thinking: Optional[bool] = None,
        enable_web_search: Optional[bool] = None,
        messages: Optional[list] = None,
    ) -> str:
        """通过 MCP prepare_reading 生成解读框架，再交给 AstrBot 默认模型成文。

        provider/api_key/base_url/model 等参数仅为兼容旧调用签名保留，
        实际成文统一走 AstrBot 默认模型，不再使用外部 LLM 凭证。
        messages 兼容旧签名：取最后一条 user 内容作为 question。
        """
        q = question or ""
        if not q and messages:
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    q = str(msg.get("content") or "")
                    break
        framework = await self.prepare_reading(
            type=type, question=q or "请解读", topic=topic,
            birth=birth, chart=chart, target_year=target_year,
        )
        framework_text = _extract_text(framework) or json.dumps(framework, ensure_ascii=False)
        if self.llm_caller is None:
            return framework_text
        prompt = (
            "你是命灵，一个温和、口语化的陪伴者。下面是一份命理 MCP 工具生成的解读框架，"
            "请按框架用朋友聊天口吻写一段解读：先接住问题，再讲人话，不堆术语、不宿命论；"
            "结尾给一个具体可执行的小建议。\n\n"
            f"用户问题：{q or '（未指定）'}\n\n解读框架：\n{framework_text[:8000]}"
        )
        try:
            return await self.llm_caller(prompt, session_id="mingling_interpret")
        except Exception as e:
            logger.debug(f"[mingling.mcp] interpret LLM 成文失败，返回框架: {e}")
            return framework_text


def build_mcp_client(
    config: Optional[dict] = None,
    context: Any = None,
    *,
    llm_caller: Optional[Callable[..., Awaitable[str]]] = None,
):
    """构造命理客户端：唯一通道是 AstrBot 的命理 MCP server。"""
    cfg = dict(config or {})
    try:
        timeout = int(cfg.get("mingbu_mcp_timeout") or DEFAULT_MCP_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_MCP_TIMEOUT
    return MingbuMcpClient(
        context=context,
        config=cfg,
        server_name=str(cfg.get("mingbu_mcp_server") or DEFAULT_MCP_SERVER),
        timeout=timeout,
        llm_caller=llm_caller,
    )
