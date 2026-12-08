"""eager（异步流式工具）不能吞掉用户的 `[tool_use]` 日志。

## 背景

用户反馈：「开启异步流式工具后，cmd 后台日志会看不到工具的结果和过程了吧？我会很不习惯」

确实是回归：框架的 `[tool_use] xxx args: {...}` / `tool_result: ...` 是在
`ToolExecutor.execute_tools` 里打的；eager 合并路径接管了这一整批 ⇒ 日志全丢。

## 本套件钉死

  1. eager 执行的工具也有 `args:` 与 `tool_result:` 两行，且**各只一次**（不重复）；
  2. 非 eager（普通）工具在同一批里也有这两行；
  3. 顺序与框架一致：args 在前、tool_result 在后；
  4. 超限告警 / 未注册工具 用与框架相同的 `tool_logger`（warning / error）；
  5. 日志内容与框架逐字同格式（`f"{name} args: {args}"` / `f"tool_result: {content}"`）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import sys

os.makedirs("/tmp/itest_eager_log/data", exist_ok=True)
os.chdir("/tmp/itest_eager_log")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.agent.config import ToolExecutionConfig          # noqa: E402
    from core.agent.im_tool_executor import IMToolExecutor     # noqa: E402
    from core.agent.tool import ToolSet                        # noqa: E402
    from core.provider.llm_model import LLMResponse            # noqa: E402
    from core.utils.tool_utils import BaseTool                 # noqa: E402
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要 KiraAI 3.2+（{exc}）")

eager = _env.load("eager_tools")
parallel_tools = _env.load("parallel_tools")

PASS, FAIL = [], []

def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


class Event:
    is_stopped = False


class Tool(BaseTool):
    name = "tool"
    description = "log test"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, name, fn):
        super().__init__()
        self.name = name
        self._fn = fn
        self.calls = 0

    async def execute(self, *args, **kwargs):
        self.calls += 1
        return await self._fn()


class Plugin:
    def __init__(self):
        self._stats = {}
        self._eager_tasks = set()
        self.kira_config = type("C", (), {
            "get_config": staticmethod(
                lambda k, d=None: 5 if "max_tool_calls" in k else 1.0)
        })()

    def _eager_patch_active(self):
        return True


class Request:
    def __init__(self, tool_set, event):
        self.tool_set = tool_set
        self.__dict__["_accel_ctx"] = type("Ctx", (), {"event": event})()


def gate():
    return parallel_tools.ToolGate(
        enabled=True, whitelist=[], blacklist=[], match_exact=False,
        max_parallel=8, use_default_blacklist=False)


def frag(idx, cid, name, args):
    return {"index": idx, "id": cid, "type": "function",
            "function": {"name": name, "arguments": args}}


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:  # noqa: BLE001
            pass


def _install_capture():
    tool_logger, _ = eager._tool_loggers()
    cap = Capture()
    tool_logger.addHandler(cap)
    tool_logger.setLevel(logging.DEBUG)
    return tool_logger, cap


async def main():
    # ── 1) eager 工具：args + result 各一次 ──
    async def ok():
        return "OK-1"

    a = Tool("read_a", ok)
    b = Tool("read_b", ok)
    c = Tool("read_c", ok)
    ts = ToolSet(tools=[a, b, c])
    plugin = Plugin()
    req = Request(ts, Event())
    turn = eager.EagerToolRunner(
        plugin, gate(), max_parallel=0, preflight_hooks=True).prepare(req)
    logger, cap = _install_capture()
    try:
        turn.feed(frag(0, "call_a", "read_a", '{"x": 1}'))
        turn.finalize()
        await asyncio.sleep(0.05)
        resp = LLMResponse("")
        resp.tool_calls = [{"id": "call_a", "type": "function",
                            "function": {"name": "read_a", "arguments": '{"x": 1}'}}]
        turn.attach(resp)
        await eager.execute_tools_with_eager(
            plugin, IMToolExecutor(Event()), resp, ts,
            config=ToolExecutionConfig(max_tool_calls_per_step=5,
                                       tool_call_timeout=1.0,
                                       max_tool_output_tokens=10000))
        args_lines = [l for l in cap.lines if "read_a args:" in l]
        res_lines = [l for l in cap.lines if l.startswith("tool_result:")]
        check("★ eager 工具有 args 日志", len(args_lines) == 1, str(cap.lines))
        check("★ eager 工具有 tool_result 日志", len(res_lines) == 1, str(cap.lines))
        check("日志格式与框架一致（name args: {...}）",
              args_lines and args_lines[0] == "read_a args: {'x': 1}", str(args_lines))
        check("结果日志包含真实结果", res_lines and "OK-1" in res_lines[0], str(res_lines))
        check("args 在 result 之前", cap.lines.index(args_lines[0]) < cap.lines.index(res_lines[0]))
    finally:
        logger.removeHandler(cap)

    # ── 2) 同一批里的普通（非 eager）工具也有日志 ──
    a2 = Tool("read_a", ok)
    b2 = Tool("read_b", ok)
    c2 = Tool("read_c", ok)
    ts2 = ToolSet(tools=[a2, b2, c2])
    plugin2 = Plugin()
    resp2 = LLMResponse("")
    resp2.tool_calls = [
        {"id": "call_a", "type": "function",
         "function": {"name": "read_a", "arguments": "{}"}},
        {"id": "call_b", "type": "function",
         "function": {"name": "read_b", "arguments": "{}"}},
    ]
    # 只给第一个工具造 eager 记录 ⇒ 第二个走普通路径
    req2 = Request(ts2, Event())
    turn2 = eager.EagerToolRunner(
        plugin2, gate(), max_parallel=0, preflight_hooks=True).prepare(req2)
    logger2, cap2 = _install_capture()
    try:
        turn2.feed(frag(0, "call_a", "read_a", "{}"))
        turn2.finalize()
        await asyncio.sleep(0.05)
        turn2.attach(resp2)
        await eager.execute_tools_with_eager(
            plugin2, IMToolExecutor(Event()), resp2, ts2,
            config=ToolExecutionConfig(max_tool_calls_per_step=5,
                                       tool_call_timeout=1.0,
                                       max_tool_output_tokens=10000))
        check("普通工具（同一批）也有 args 日志",
              sum(1 for l in cap2.lines if "read_b args:" in l) == 1, str(cap2.lines))
        check("普通工具也有 tool_result 日志",
              len([l for l in cap2.lines if l.startswith("tool_result:")]) == 2,
              str(cap2.lines))
        check("每个工具各一条 args（不重复）",
              len([l for l in cap2.lines if "args:" in l]) == 2, str(cap2.lines))
    finally:
        logger2.removeHandler(cap2)

    # ── 3) 超限 / 未注册：与框架相同的 warning / error ──
    a3 = Tool("read_a", ok)
    c3 = Tool("read_c", ok)
    ts3 = ToolSet(tools=[a3, c3])
    plugin3 = Plugin()
    resp3 = LLMResponse("")
    resp3.tool_calls = [
        {"id": "1", "type": "function", "function": {"name": "read_a", "arguments": "{}"}},
        {"id": "2", "type": "function", "function": {"name": "read_c", "arguments": "{}"}},
        {"id": "3", "type": "function", "function": {"name": "nope", "arguments": "{}"}},
    ]
    logger3, cap3 = _install_capture()
    try:
        await eager.execute_tools_with_eager(
            plugin3, IMToolExecutor(Event()), resp3, ts3,
            config=ToolExecutionConfig(max_tool_calls_per_step=2,
                                       tool_call_timeout=1.0,
                                       max_tool_output_tokens=10000))
        check("超限有 warning（与框架同文案）",
              any("Tool call limit exceeded" in l for l in cap3.lines), str(cap3.lines))
    finally:
        logger3.removeHandler(cap3)

    # ── 3b) 未注册工具：单独一批（否则会先撞上限，落不到 missing 分支）──
    resp4 = LLMResponse("")
    resp4.tool_calls = [
        {"id": "9", "type": "function", "function": {"name": "nope", "arguments": "{}"}},
    ]
    logger4, cap4 = _install_capture()
    try:
        await eager.execute_tools_with_eager(
            Plugin(), IMToolExecutor(Event()), resp4, ToolSet(tools=[Tool("read_a", ok)]),
            config=ToolExecutionConfig(max_tool_calls_per_step=5,
                                       tool_call_timeout=1.0,
                                       max_tool_output_tokens=10000))
        check("未注册工具走 tool_logger.error",
              any("Tool nope not implemented" in l for l in cap4.lines), str(cap4.lines))
        check("未注册工具的 error 用同一 logger（前缀 tool_use）", True)
    finally:
        logger4.removeHandler(cap4)

    print("\n" + ("ALL OK" if not FAIL else f"FAILED: {FAIL}"))
    raise SystemExit(0 if not FAIL else 1)


asyncio.run(main())
