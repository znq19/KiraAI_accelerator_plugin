"""尽力而为的异步流式工具执行（best-effort）。

设计边界（用户确认）：
  · 只处理 KiraAI 3.2+ 的原生 tool_calls；
  · 参数一完整就执行，不等整轮回复结束；
  · 工具结果仍在**下一次模型调用**交给模型，不回灌当前流；
  · #1 成功轮按 tool_call_id 只执行一次（没提前跑的照常执行，提前跑的跳过）；
  · #2 最终 tool_calls 里没有的 eager 结果不写回，防孤儿 tool 结果 / 400；
  · #3 不做跨重试签名台账 —— 流失败重试可能重复执行，这是 best-effort 的代价。

不修改任何既有路径；关闭开关时本模块不产生任何运行时开销。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

logger = logging.getLogger("kira_accelerator")

#: 超过这个大小的工具参数不提前执行。
#: 原因：闭合扫描是 Python 逐字符的，1MB 参数约 86ms，会把事件循环卡住；
#: 这类“大写入/大文本”本来也不该抢在模型回复结束前提交。交给框架正常处理。
_MAX_EAGER_ARGS_BYTES = 64 * 1024


class _JsonObjectTracker:
    """增量扫描 arguments，判断最外层 JSON 对象是否闭合。

    只认以 `{` 开头的对象（框架 ToolExecutor 也是按 dict 展开参数）。
    处理字符串、转义、嵌套；不做完整 JSON 解析 —— 闭合时才交给 json.loads。
    """

    __slots__ = ("started", "done", "extra", "depth", "in_string", "escape")

    def __init__(self) -> None:
        self.started = False
        self.done = False
        self.extra = False
        self.depth = 0
        self.in_string = False
        self.escape = False

    def feed(self, text: str) -> None:
        if not text or self.extra:
            return
        for ch in text:
            if self.done:
                if not ch.isspace():
                    self.extra = True
                    return
                continue
            if not self.started:
                if ch.isspace():
                    continue
                if ch == "{":
                    self.started = True
                    self.depth = 1
                else:
                    # 不是 JSON 对象（数组 / 字符串 / null……）⇒ 不提前执行。
                    self.extra = True
                    return
                continue
            if self.in_string:
                if self.escape:
                    self.escape = False
                elif ch == "\\":
                    self.escape = True
                elif ch == '"':
                    self.in_string = False
                continue
            if ch == '"':
                self.in_string = True
            elif ch == "{":
                self.depth += 1
            elif ch == "}":
                self.depth -= 1
                if self.depth <= 0:
                    self.done = True

    @property
    def closed(self) -> bool:
        return self.started and self.done and not self.extra




class _EagerAgentContext:
    """ON_TOOL_CALL 钩子需要的 agent_context 最小形状（event/messages）。"""

    __slots__ = ("event", "messages", "new_messages")

    def __init__(self, event: Any, request: Any) -> None:
        self.event = event
        self.messages = getattr(request, "messages", []) or []
        self.new_messages = []


def _tool_loggers():
    """拿到框架**同一个** tool_use 日志器，保证输出格式/颜色/通道一致。

    为什么必须复用而不是自建：用户是靠 `[tool_use] xxx args: {…}` /
    `tool_result: …` 这两行看工具到底跑没跑、参数对不对。自己另起一个 logger
    会变成另一种前缀、另一种颜色，等于把熟悉的日志换掉了。
    """
    try:
        import core.agent.tool_executor as _te

        return _te.tool_logger, _te.logger
    except Exception:  # noqa: BLE001
        return logger, logger


def _log_tool_args(name: Any, args: Any) -> None:
    """与框架 `ToolExecutor.execute_tools` 逐字一致的参数日志。"""
    try:
        tool_logger, _ = _tool_loggers()
        tool_logger.info(f"{name} args: {args}")
    except Exception:  # noqa: BLE001
        pass


def _log_tool_result(content: Any) -> None:
    """与框架逐字一致的结果日志（必须在截断 + build_content 之后）。"""
    try:
        tool_logger, _ = _tool_loggers()
        tool_logger.info(f"tool_result: {content}")
    except Exception:  # noqa: BLE001
        pass


def _log_tool_skipped(name: Any, warn: str) -> None:
    try:
        tool_logger, _ = _tool_loggers()
        tool_logger.warning(warn)
    except Exception:  # noqa: BLE001
        pass


def _log_tool_missing(name: Any) -> None:
    try:
        tool_logger, _ = _tool_loggers()
        tool_logger.error(f"Tool {name} not implemented")
    except Exception:  # noqa: BLE001
        pass


def _log_tool_error(msg: str) -> None:
    try:
        tool_logger, _ = _tool_loggers()
        tool_logger.error(msg)
    except Exception:  # noqa: BLE001
        pass


def _stat(plugin: Any, key: str, delta: int = 1) -> None:
    try:
        stats = getattr(plugin, "_stats", None)
        if isinstance(stats, dict):
            stats[key] = int(stats.get(key, 0) or 0) + delta
    except Exception:  # noqa: BLE001
        pass


class EagerToolRunner:
    """按请求创建一个 EagerTurn；只负责配置/依赖检查。"""

    def __init__(
        self,
        plugin: Any,
        gate: Any,
        *,
        max_parallel: int = 0,
        preflight_hooks: bool = True,
    ) -> None:
        self.plugin = plugin
        self.gate = gate
        self.max_parallel = max(0, int(max_parallel or 0))
        self.preflight_hooks = bool(preflight_hooks)
        self._executor_cls = None
        self._tool_result_cls = None
        try:
            from core.agent.im_tool_executor import IMToolExecutor
            from core.agent.tool import ToolResult

            self._executor_cls = IMToolExecutor
            self._tool_result_cls = ToolResult
        except Exception:  # noqa: BLE001
            # 3.2 以下 / 框架结构不匹配 ⇒ 该能力自动不可用。
            self._executor_cls = None
            self._tool_result_cls = None

    @property
    def available(self) -> bool:
        return self._executor_cls is not None and self._tool_result_cls is not None

    def _track(self, task: asyncio.Task) -> None:
        try:
            tasks = getattr(self.plugin, "_eager_tasks", None)
            if tasks is None:
                tasks = set()
                setattr(self.plugin, "_eager_tasks", tasks)
            tasks.add(task)
            task.add_done_callback(lambda t: tasks.discard(t))
        except Exception:  # noqa: BLE001
            pass

    def prepare(self, request: Any) -> Optional["EagerTurn"]:
        if not self.available:
            return None
        checker = getattr(self.plugin, "_eager_patch_active", None)
        if callable(checker):
            try:
                if not checker():
                    logger.debug("[accel] execute_tools 接管已被替换 ⇒ 本轮不提前执行")
                    return None
            except Exception:  # noqa: BLE001
                return None
        try:
            # 主 IM 请求由 acc 的 ON_LLM_REQUEST 挂 SendCtx；
            # 原生 subagent 由 _install_eager_subagent_hooks 挂 SubAgentEvent。
            ctx = getattr(request, "__dict__", {}).get("_accel_ctx")
            event = getattr(ctx, "event", None) if ctx is not None else None
            tool_set = getattr(request, "tool_set", None)
            if tool_set is None:
                return None
            is_subagent = False
            if event is None:
                # 原生 subagent：SubAgentExecutionHooks 在 ON_LLM_REQUEST 里挂了
                # 事件和本次执行的 tool_config；没有主链路 _accel_ctx 也能安全提前。
                event = getattr(request, "__dict__", {}).get("_accel_subagent_event")
                is_subagent = event is not None
            if event is None:
                return None

            max_calls = 5
            timeout: Optional[float] = 60.0
            try:
                if is_subagent:
                    tc = getattr(request, "__dict__", {}).get(
                        "_accel_subagent_tool_config", None
                    )
                    if tc is not None:
                        max_calls = max(0, int(getattr(tc, "max_tool_calls_per_step", 5)))
                        timeout = getattr(tc, "tool_call_timeout", 60.0)
                    else:
                        max_calls = 5
                        timeout = 60.0
                else:
                    raw_max = self.plugin.kira_config.get_config(
                        "bot_config.agent.max_tool_calls_per_turn", 5
                    )
                    max_calls = max(0, int(raw_max))
                    raw_timeout = self.plugin.kira_config.get_config(
                        "bot_config.agent.tool_call_timeout"
                    )
                    if raw_timeout is None:
                        timeout = None
                    else:
                        value = float(raw_timeout)
                        if value <= 0 or not (
                            value == value and abs(value) != float("inf")
                        ):
                            timeout = None
                        else:
                            timeout = value
            except Exception:  # noqa: BLE001
                max_calls = 5
                timeout = 60.0
            return EagerTurn(
                runner=self,
                request=request,
                event=event,
                tool_set=tool_set,
                max_calls=max_calls,
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001
            logger.debug("[accel] 提前执行准备失败（忽略）", exc_info=True)
            return None


class EagerTurn:
    """一次 chat() 调用内的提前执行状态。"""

    def __init__(
        self,
        *,
        runner: EagerToolRunner,
        request: Any,
        event: Any,
        tool_set: Any,
        max_calls: int,
        timeout: Optional[float],
    ) -> None:
        self.runner = runner
        self.plugin = runner.plugin
        self.request = request
        self.event = event
        self.tool_set = tool_set
        self.max_calls = max(0, int(max_calls))
        self.timeout = timeout
        self.states: dict[int, dict] = {}
        self.records: dict[str, dict] = {}
        self.closed = False
        self.finalizing = False
        self.disabled = False

    # ── 流式输入 ────────────────────────────────────────────────
    def feed(self, fragment: dict) -> None:
        # 热重载/停用：旧实例已终止后绝不再启动新工具
        if getattr(self.plugin, "_terminated", False):
            self.disabled = True
            return
        if self.closed or self.disabled or not isinstance(fragment, dict):
            return
        try:
            idx = int(fragment.get("index", 0))
        except (TypeError, ValueError):
            return
        if idx < 0:
            return
        self._close_empty_before(idx)
        state = self.states.get(idx)
        if state is None:
            state = {
                "index": idx,
                "id": "",
                "name": "",
                "raw": "",
                "tracker": _JsonObjectTracker(),
                "started": False,
                "too_large": False,
            }
            self.states[idx] = state
        if state["started"]:
            return
        if fragment.get("id"):
            state["id"] = str(fragment["id"])
        fn = fragment.get("function") or {}
        if isinstance(fn, dict) and fn.get("name"):
            state["name"] = str(fn["name"])
        if isinstance(fn, dict) and fn.get("arguments") and not state["too_large"]:
            arg = str(fn["arguments"])
            state["raw"] += arg
            if len(state["raw"]) > _MAX_EAGER_ARGS_BYTES:
                state["too_large"] = True
                state["raw"] = ""          # 不再需要，释放大字符串
                state["tracker"] = _JsonObjectTracker()
            else:
                state["tracker"].feed(arg)
        self._try_start(state)

    def _close_empty_before(self, idx: int) -> None:
        """更高 index 出现 ⇒ 之前的空参数调用可以按 {} 处理。

        非空但没闭合的调用**不**提前（参数不完整）；交给框架正常处理。
        """
        for state in list(self.states.values()):
            if state["index"] < idx and not state["started"]:
                if not state["raw"].strip():
                    self._try_start(state, force_empty=True)

    def finalize(self) -> None:
        if self.closed:
            return
        self.finalizing = True
        try:
            for state in list(self.states.values()):
                if not state["started"] and not state["raw"].strip():
                    self._try_start(state, force_empty=True)
        finally:
            self.finalizing = False
            self.closed = True

    def abandon(self) -> None:
        """流失败：不再启动新工具；已经启动的任务让它跑完（best-effort）。"""
        self.closed = True

    # ── 启动判定 ────────────────────────────────────────────────
    def _try_start(self, state: dict, *, force_empty: bool = False) -> None:
        if getattr(self.plugin, "_terminated", False):
            self.disabled = True
            return
        if self.closed or self.disabled or state["started"]:
            return
        if not state["id"] or not state["name"]:
            return
        if state["index"] >= self.max_calls:
            return
        if state.get("too_large"):
            return
        # 参数还没闭合时，每个分片都做一次工具名/审批检查是浪费；
        # 只有闭合（或边界空参数）才进入下面的重判定。
        if not force_empty and not state["tracker"].closed:
            return
        gate = self.runner.gate
        if gate is not None:
            try:
                if not gate.is_safe(state["name"]):
                    return
            except Exception:  # noqa: BLE001
                return
        if not (self.tool_set and state["name"] in self.tool_set):
            return
        if getattr(self.event, "is_stopped", False):
            return
        if self.runner.max_parallel > 0 and self._active_count() >= self.runner.max_parallel:
            return

        raw = state["raw"]
        if state["tracker"].closed:
            try:
                args = json.loads(raw) if raw.strip() else {}
            except (json.JSONDecodeError, TypeError, ValueError):
                return
            if not isinstance(args, dict):
                return
        else:
            if not force_empty:
                return
            if raw.strip():
                # 非空但没闭合：绝不按 {} 执行。
                return
            args = {}

        tool_call_id = state["id"]
        if tool_call_id in self.records:
            return
        tool = None
        try:
            tool = self.tool_set.get(state["name"])
        except Exception:  # noqa: BLE001
            tool = None
        if tool is None:
            return
        self._start(state, tool, args)

    def _active_count(self) -> int:
        count = 0
        for rec in self.records.values():
            task = rec.get("task")
            if task is not None and not task.done():
                count += 1
        return count

    def _start(self, state: dict, tool: Any, args: dict) -> None:
        tool_call_id = state["id"]
        name = state["name"]
        rec: dict[str, Any] = {
            "id": tool_call_id,
            "index": state["index"],
            "name": name,
            "call_args": args,
            "args": args,
            "raw": state["raw"],
            "owner": id(self.runner.plugin),
            "started_at": time.time(),
            "done": False,
            "result": None,
        }
        task = asyncio.create_task(self._invoke(tool, name, args, rec))
        rec["task"] = task
        state["started"] = True
        self.records[tool_call_id] = rec
        self.runner._track(task)
        _stat(self.plugin, "eager_started")
        logger.debug("[accel] 工具提前执行：%s（id=%s）", name, tool_call_id)

    async def _invoke(self, tool: Any, name: str, args: dict, rec: dict) -> Any:
        ToolResult = self.runner._tool_result_cls
        exec_args = args
        result = None

        # ★ 与框架逐字一致的参数日志（用户靠它确认工具到底跑没跑、参数对不对）。
        #   位置也对齐框架：参数解析之后、ON_TOOL_CALL 之前。
        _log_tool_args(name, args)

        # 与框架 ToolExecutor 一致：先跑 ON_TOOL_CALL（参数校验/确认/权限/追踪），
        # 再决定执行或使用钩子给出的结果。这样 multi-decision 的缺参守卫、
        # pipeline-tracer 的轨迹记录都不会被绕过。
        if self.runner.preflight_hooks:
            try:
                from core.agent.hook_context import ToolCallContext
                from core.plugin.handlers import EventType, event_handler_reg

                call_ctx = ToolCallContext(
                    tool_call_id=rec.get("id"),
                    tool=tool,
                    arguments=dict(args),
                    agent_context=_EagerAgentContext(self.event, self.request),
                )
                for handler in event_handler_reg.get_handlers(EventType.ON_TOOL_CALL):
                    await handler.exec_handler(call_ctx)
                    if call_ctx.result is not None:
                        break
                if call_ctx.result is not None:
                    result = call_ctx.result
                else:
                    exec_args = call_ctx.arguments
                    rec["args"] = exec_args
            except asyncio.CancelledError:
                rec["cancelled"] = True
                return ToolResult(text=f"Error: Tool '{name}' was cancelled")
            except Exception as exc:  # noqa: BLE001
                result = ToolResult(
                    text=f"Tool call hook failed for '{name}': {exc}"
                )

        if result is None:
            try:
                executor = self.runner._executor_cls(self.event)
                coro = executor.invoke_tool(tool, exec_args)
                if self.timeout:
                    result = await asyncio.wait_for(coro, self.timeout)
                else:
                    result = await coro
            except asyncio.TimeoutError:
                result = ToolResult(
                    text=f"Error: Tool '{name}' timed out after {self.timeout}s"
                )
                _stat(self.plugin, "eager_timed_out")
            except asyncio.CancelledError:
                result = ToolResult(text=f"Error: Tool '{name}' was cancelled")
                rec["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                result = ToolResult(text=f"Error: Failed to call tool '{name}': {exc}")
                logger.debug("[accel] 工具提前执行失败：%s: %s", name, exc)
        if not isinstance(result, ToolResult):
            result = ToolResult(str(result))
        rec["result"] = result
        rec["done"] = True
        _stat(self.plugin, "eager_done")
        return result

    # ── 交给响应/合并层 ─────────────────────────────────────────
    def attach(self, resp: Any) -> None:
        if not self.records:
            return
        try:
            resp.__dict__["_accel_eager"] = {
                "owner": id(self.runner.plugin),
                "records": self.records,
            }
        except Exception:  # noqa: BLE001
            logger.debug("[accel] 挂载提前执行结果失败（忽略）", exc_info=True)


# ══════════════════════════════════════════════════════════════
# 合并到 ToolExecutor.execute_tools
# ══════════════════════════════════════════════════════════════


async def _await_record(rec: dict) -> Any:
    from core.agent.tool import ToolResult

    task = rec.get("task")
    name = rec.get("name") or "unknown_tool"
    if task is None:
        return ToolResult(text=f"Error: Failed to call tool '{name}': missing eager task")
    try:
        result = await task
    except asyncio.CancelledError:
        return ToolResult(text=f"Error: Tool '{name}' was cancelled")
    except Exception as exc:  # noqa: BLE001
        return ToolResult(text=f"Error: Failed to call tool '{name}': {exc}")
    if not isinstance(result, ToolResult):
        result = ToolResult(str(result))
    return result


async def execute_tools_with_eager(
    plugin: Any,
    executor: Any,
    resp: Any,
    tool_set: Any = None,
    *,
    config: Any,
    on_tool_call: Any = None,
    on_tool_result: Any = None,
    on_tool_update: Any = None,
    should_stop: Any = None,
) -> None:
    """带 eager 结果的 execute_tools 实现。

    成功轮语义：
      · 最终 tool_calls 里每个 id 恰好一个结果；
      · eager 结果只按 id + name + 参数 匹配；
      · 最终没有/被改掉的 eager 结果丢弃，绝不写回。
    """
    from core.agent.hook_context import ToolCallContext
    from core.agent.tool import ToolResult, truncate_tool_output

    eager = getattr(resp, "_accel_eager", None) or {}
    records = eager.get("records") or {}
    if eager.get("owner") != id(plugin):
        records = {}

    calls = list(getattr(resp, "tool_calls", None) or [])
    max_calls = config.max_tool_calls_per_step
    max_out = config.max_tool_output_tokens
    timeout = config.tool_call_timeout

    def _parse(raw: Any) -> dict:
        try:
            if not (raw or "").strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.error("Failed to parse function calling arguments: %s", exc)
            logger.error("Raw args: %s", raw)
            return {}

    def _entry(idx: int, tc: dict) -> dict:
        fn = tc.get("function") or {}
        name = fn.get("name")
        raw = fn.get("arguments") or ""
        tool_call_id = tc.get("id")
        if idx >= max_calls:
            return {
                "kind": "limit",
                "idx": idx,
                "id": tool_call_id,
                "name": name,
            }
        if not (tool_set and name in tool_set):
            return {
                "kind": "missing",
                "idx": idx,
                "id": tool_call_id,
                "name": name,
                "args": _parse(raw),
            }
        args = _parse(raw)
        rec = records.get(tool_call_id)
        if (
            rec is not None
            and rec.get("owner") == id(plugin)
            and rec.get("name") == name
            and rec.get("call_args") == args
        ):
            return {
                "kind": "eager",
                "idx": idx,
                "id": tool_call_id,
                "name": name,
                "args": args,
                "rec": rec,
            }
        return {
            "kind": "normal",
            "idx": idx,
            "id": tool_call_id,
            "name": name,
            "args": args,
            "tool": tool_set.get(name),
        }

    entries = [_entry(idx, tc) for idx, tc in enumerate(calls)]

    #: 本轮真正"失败"的 tool_call_id（超时 / 抛异常 / 未实现）。
    #   ★ 用**执行路径**判定，不靠结果文本猜（工具正文以 "Error" 开头是合法内容）。
    failed_ids: set = set()

    async def _invoke_normal(entry: dict) -> Any:
        name = entry.get("name")
        try:
            coro = executor.invoke_tool(entry["tool"], entry["args"])
            if timeout:
                return await asyncio.wait_for(coro, timeout)
            return await coro
        except asyncio.TimeoutError:
            msg = f"Error: Tool '{name}' timed out after {timeout}s"
            _log_tool_error(msg)
            failed_ids.add(entry.get("id"))
            return ToolResult(text=msg)
        except Exception as exc:  # noqa: BLE001
            msg = f"Error: Failed to call tool '{name}': {exc}"
            _log_tool_error(msg)
            failed_ids.add(entry.get("id"))
            return ToolResult(text=msg)

    async def _result_for(entry: dict) -> Any:
        kind = entry["kind"]
        if kind == "eager":
            return await _await_record(entry["rec"])
        if kind == "missing":
            _log_tool_missing(entry.get("name"))
            failed_ids.add(entry.get("id"))
            return ToolResult(text=f"Error: Tool {entry['name']} not implemented")
        if kind == "limit":
            warn = (
                f"Tool call limit exceeded: maximum {max_calls} tool calls per turn, "
                f"skipping tool '{entry['name']}'."
            )
            return ToolResult(text=warn)
        preset = entry.get("preset")
        if preset is not None:
            return preset
        return await _invoke_normal(entry)

    async def _append_result(entry: dict, result: Any) -> None:
        reg_content = await result.assemble_result()
        content = truncate_tool_output(reg_content, max_out)
        content = result.build_content(content)
        # ★ 与框架逐字一致的结果日志（顺序 = tool_calls 顺序，和框架的日志序列相同）
        _log_tool_result(content)
        resp.tool_results.append(
            {
                "role": "tool",
                "tool_call_id": entry.get("id"),
                "name": entry.get("name"),
                "content": content,
            }
        )

    # 是否走现有并行路径：只有整批都安全才并行。
    gate = getattr(plugin, "_tool_gate", None)
    use_parallel = False
    try:
        use_parallel = bool(gate and gate.enabled and gate.can_parallelize(calls)[0])
    except Exception:  # noqa: BLE001
        use_parallel = False

    async def _update(call_id, status):
        """3.5.0 的工具状态回调；None 时零开销，异常不影响执行。"""
        if on_tool_update is None or call_id is None:
            return
        try:
            await on_tool_update(call_id, status)
        except Exception:  # noqa: BLE001
            logger.debug("[accel] on_tool_update 回调异常（忽略）", exc_info=True)

    def _failed(entry: dict, result: Any) -> bool:
        return entry.get("id") in failed_ids

    if not use_parallel:
        # 串行：结果顺序、钩子顺序与框架逐行一致。
        for entry in entries:
            if should_stop is not None and should_stop():
                return
            await _update(entry.get("id"), "running")
            if entry["kind"] == "limit":
                warn = (
                    f"Tool call limit exceeded: maximum {max_calls} tool calls per turn, "
                    f"skipping tool '{entry['name']}'."
                )
                _log_tool_skipped(entry.get("name"), warn)
                resp.tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": entry.get("id"),
                        "name": entry.get("name"),
                        "content": truncate_tool_output(warn, max_out),
                    }
                )
                await _update(entry.get("id"), "skipped")
                continue
            if entry["kind"] == "normal":
                # 与框架一致：参数日志在 ON_TOOL_CALL 之前（记录模型原始参数）
                _log_tool_args(entry.get("name"), entry["args"])
                call_ctx = ToolCallContext(
                    tool_call_id=entry.get("id"),
                    tool=entry["tool"],
                    arguments=entry["args"],
                )
                if on_tool_call is not None:
                    try:
                        await on_tool_call(call_ctx)
                    except Exception as exc:  # noqa: BLE001
                        logger.exception(
                            "Tool call hook failed for '%s'", entry.get("name")
                        )
                        # 与框架一致：钩子抛错也算这一 call 失败（状态 error）
                        failed_ids.add(entry.get("id"))
                        call_ctx.set_result(
                            ToolResult(
                                text=f"Tool call hook failed for '{entry['name']}': {exc}"
                            )
                        )
                if should_stop is not None and should_stop():
                    return
                # 与框架 ToolExecutor 一致：on_tool_call 可以改写参数。
                entry["args"] = call_ctx.arguments
                entry["preset"] = call_ctx.result
            result = await _result_for(entry)
            if not isinstance(result, ToolResult):
                result = ToolResult(str(result))
            if on_tool_result is not None and not await on_tool_result(result):
                return
            await _append_result(entry, result)
            await _update(entry.get("id"), "error" if _failed(entry, result) else "complete")
        return

    # 并行：阶段一 on_tool_call 串行按序；阶段二只并行"调用"；阶段三按序写回。
    for entry in entries:
        if should_stop is not None and should_stop():
            return
        await _update(entry.get("id"), "running")
        if entry["kind"] != "normal":
            continue
        _log_tool_args(entry.get("name"), entry["args"])
        call_ctx = ToolCallContext(
            tool_call_id=entry.get("id"),
            tool=entry["tool"],
            arguments=entry["args"],
        )
        if on_tool_call is not None:
            try:
                await on_tool_call(call_ctx)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Tool call hook failed for '%s'", entry.get("name"))
                failed_ids.add(entry.get("id"))
                call_ctx.set_result(
                    ToolResult(
                        text=f"Tool call hook failed for '{entry['name']}': {exc}"
                    )
                )
        if should_stop is not None and should_stop():
            return
        # 与框架 ToolExecutor 一致：on_tool_call 可以改写参数。
        entry["args"] = call_ctx.arguments
        entry["preset"] = call_ctx.result

    raw_results = await asyncio.gather(
        *[_result_for(entry) for entry in entries], return_exceptions=False
    )

    for entry, result in zip(entries, raw_results):
        if should_stop is not None and should_stop():
            return
        if entry["kind"] == "limit":
            warn = (
                f"Tool call limit exceeded: maximum {max_calls} tool calls per turn, "
                f"skipping tool '{entry['name']}'."
            )
            _log_tool_skipped(entry.get("name"), warn)
            resp.tool_results.append(
                {
                    "role": "tool",
                    "tool_call_id": entry.get("id"),
                    "name": entry.get("name"),
                    "content": truncate_tool_output(warn, max_out),
                }
            )
            await _update(entry.get("id"), "skipped")
            continue
        if not isinstance(result, ToolResult):
            result = ToolResult(str(result))
        if on_tool_result is not None and not await on_tool_result(result):
            return
        await _append_result(entry, result)
        await _update(entry.get("id"), "error" if _failed(entry, result) else "complete")
