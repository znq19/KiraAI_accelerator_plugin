"""热重载 / 热配置竞态：在途流式回复不能重复投递（1.2.2）。

背景（1.2.1 复现）：框架 `update_plugin_config` / `reload` 只 terminate 旧实例
并新建实例，**不取消在途 agent/流式任务**；旧 `StreamEngine` 的 `emit` 闭包
仍绑定旧插件实例。旧版 `_emit_segment` 没有终止守卫 ⇒ 旧引擎继续抢发后半段，
而旧实例的 `_sent_ledger` / `_early_results` 不会带给新实例 ⇒ 新实例解析时
不知道已发段，框架把整段再发一遍。

本套件钉死：
  A. 同版本热配置（旧实例 terminate → 新实例接管）：
     · 旧引擎 terminate 后不再抢发（`_emit_segment` 返回 False）；
     · 新实例 `_remember_active_response` 从 resp / event 认领已发段与结果；
     · 最终只投递 A、B 各一次，序列化 message_id = [M1, M2]。
  B. 跨版本热重载（旧版 1.2.1 没有结果快照）：resp 仅带 `_accel_early_sent_segments`
     ⇒ 新实例仍跳过已发段、不重复投递（已发段 message_id 允许为空占位）。
  C. 无已发标记 / 无 event 的调用安全，不伪造台账。
  D. 流已结束、ON_LLM_RESPONSE 之后才热重载：旧 terminate 把在途状态写共享
     ctx，新 initialize 认领并清槽（不重复、ID 仍对位）。

Run: python3 tests/test_hot_reload_race.py
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.workflow.src.im.output_parser import XMLOutputParser  # noqa: E402
except Exception:  # noqa: BLE001
    print("当前 KiraAI 无 XMLOutputParser（<3.5.3）—— 本套件无适用断言")
    raise SystemExit(0)

from core.chat.message_elements import Text  # noqa: E402
from core.chat.message_utils import KiraIMSentResult  # noqa: E402
from core.chat.session import Session  # noqa: E402
from core.provider import LLMResponse  # noqa: E402
from core.provider.llm_model import LLMStreamChunk  # noqa: E402
from core.tag.base import BaseTag  # noqa: E402
from core.tag.tag_registry import TagSet  # noqa: E402
from core.workflow.src.im.message_delivery import MessageDeliveryService  # noqa: E402

main_mod = _env.load("main")
PASS, FAIL = [], []

def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))

SID = "test:gm:1"
A = "<msg><text>热重载前</text></msg>"
B = "<msg><text>热重载后</text></msg>"
FULL = A + B

class TextTag(BaseTag):
    name = "text"

    async def handle(self, value, **kwargs):
        return [Text(value)] if value else []

class FakeAdapter:
    def __init__(self):
        self.sent = []
        self.first = None
        self.info = types.SimpleNamespace(platform="test")
        self.bot = types.SimpleNamespace(user_id="bot1", nickname="Bot")

    def get_capability(self, cap):
        return self

    async def send_group_message(self, pid, chain):
        text = "".join(getattr(e, "text", "") for e in chain)
        self.sent.append(text)
        if self.first is not None and len(self.sent) == 1:
            self.first.set()
        return KiraIMSentResult(message_id="M%d" % len(self.sent))

    async def send_direct_message(self, pid, chain):
        return await self.send_group_message(pid, chain)

class FakeAdapters:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, name):
        return self.adapter

class FakeConfig:
    def get_config(self, key, default=None):
        return default

class Delivery(MessageDeliveryService):
    min_message_delay = 0.0
    max_message_delay = 0.0

    def __init__(self, adapter):
        self.kira_config = FakeConfig()
        self.adapter_mgr = FakeAdapters(adapter)
        self.persona_mgr = None
        self.message_history = None
        self.session_locks = {}

class Ev:
    def __init__(self, event_id="ev-hot"):
        self.sid = SID
        self.event_id = event_id
        self.is_stopped = False
        self.bot = None

def make_ctx(delivery, parser):
    ctx = types.SimpleNamespace(
        message_delivery=delivery,
        message_processor=types.SimpleNamespace(
            min_message_delay=0.0,
            max_message_delay=0.0,
            im_workflow=types.SimpleNamespace(
                ctx=types.SimpleNamespace(output_parser=parser)
            ),
        ),
        adapter_mgr=None, config={}, event_bus=None, persona_mgr=None,
        sticker_mgr=None, tool_mgr=None, session_mgr=None, prompt_mgr=None,
        provider_mgr=None, db=None, plugin_mgr=None,
        get_plugin_data_dir=lambda: "/tmp/accel_hotreload/data/plugin",
    )

    async def ctx_send(session, chain):
        if isinstance(session, str):
            session = Session.from_sid(session)
        return await delivery.send_message_chain(session, chain)

    ctx.send_message_chain = ctx_send
    return ctx

def make_plugin(delivery, parser, ctx=None):
    if ctx is None:
        ctx = make_ctx(delivery, parser)
    return main_mod.AcceleratorPlugin(ctx=ctx, cfg={"section_stream": {"early_send": True}})

class MidStreamClient:
    def __init__(self, release):
        self.release = release
        self.model = types.SimpleNamespace(
            provider_id="p", model_id="m", provider_name="P",
            provider_config={}, model_config={})

    def chat_stream(self, request, **kw):
        async def gen():
            yield LLMStreamChunk(delta_text=A)
            await self.release.wait()
            yield LLMStreamChunk(delta_text=B, is_final=True)
        return gen()

    async def chat(self, request, **kw):
        raise AssertionError("不应走非流式")

async def case_same_version_hot_config():
    print("\n[A] 同版本热配置：流式中途 terminate → 新实例接管，不重复")
    adapter = FakeAdapter()
    adapter.first = asyncio.Event()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    old = make_plugin(delivery, parser)
    old._install_early_sent_strip()
    release = asyncio.Event()
    ev = Ev()
    sctx = main_mod.SendCtx(ev.sid, ev, ts)
    req = types.SimpleNamespace(__dict__={}, messages=[], system_prompt=[],
                                user_prompt=[], tool_set=None)
    req.__dict__["_accel_ctx"] = sctx
    engine = old._make_engine(req)
    task = asyncio.create_task(engine.run(MidStreamClient(release), req))
    try:
        await asyncio.wait_for(adapter.first.wait(), timeout=3)
        check("抢发首段 A 成功", adapter.sent == ["热重载前"], str(adapter.sent))

        await old.terminate()
        check("旧实例 terminate 标记生效", old._terminated is True)
        # 旧引擎已创建的 emit 闭包：terminate 后直接调用必须拒发
        stopped = await old._emit_segment(B, sctx)
        check("★ terminate 后旧 _emit_segment 返回 False（不再抢发）",
              stopped is False and adapter.sent == ["热重载前"],
              f"stopped={stopped} sent={adapter.sent}")

        new = make_plugin(delivery, parser)
        new._install_early_sent_strip()
        release.set()
        resp = await asyncio.wait_for(task, timeout=3)
        check("旧引擎返回完整文本（未丢 B）", resp.text_response == FULL,
              repr(resp.text_response))
        check("旧引擎未再投递 B", adapter.sent == ["热重载前"], str(adapter.sent))

        # 框架随后派发 ON_LLM_RESPONSE → 新实例认领旧 resp
        await new._remember_active_response(ev, resp)
        key = new._ckey(ev.sid, ev.event_id)
        check("★ 新实例认领旧 resp（_resp_by_sid / 台账 / 结果）",
              new._resp_by_sid.get(key) is resp
              and new._sent_ledger.get(key) == [A]
              and [getattr(r, "message_id", None) for r in (new._early_results.get(key) or [])] == ["M1"],
              f"ledger={new._sent_ledger.get(key)} early={new._early_results.get(key)}")

        parsed = XMLOutputParser().parse(FULL, ts)
        await parsed.prepare()
        check("★ 解析只发剩余 B（A 被跳过）", len(parsed.actions) == 1,
              f"actions={len(parsed.actions)}")
        for action in parsed.actions:
            result = await delivery.send_message_chain(Session.from_sid(ev.sid), action)
            parsed.attach_message_id(action, result)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 最终 A/B 各投递一次", adapter.sent == ["热重载前", "热重载后"],
              str(adapter.sent))
        check("★ 序列化保留两段且 message_id = [M1, M2]", ids == ["M1", "M2"], str(ids))
        await new.terminate()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        try:
            await old.terminate()
        except Exception:
            pass

async def case_old_version_marker_only():
    print("\n[B] 跨版本热更新（旧 1.2.1 无结果快照）：仅靠 resp 标记跳过已发段")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    p = make_plugin(delivery, parser)
    p._install_early_sent_strip()
    try:
        ev = Ev("ev-old-marker")
        resp = LLMResponse(FULL)
        resp.__dict__["_accel_early_sent_segments"] = [A, B]
        resp.__dict__["_accel_full_text"] = FULL
        await p._remember_active_response(ev, resp)
        key = p._ckey(ev.sid, ev.event_id)
        check("认领了 resp 上的已发段标记", p._sent_ledger.get(key) == [A, B],
              str(p._sent_ledger.get(key)))
        parsed = XMLOutputParser().parse(FULL, ts)
        await parsed.prepare()
        check("★ 已发的 A/B 均跳过 ⇒ 不重复投递", len(parsed.actions) == 0,
              f"actions={len(parsed.actions)}")
        check("实际没有额外发送", adapter.sent == [], str(adapter.sent))
        raw = parsed.serialize()
        check("模型历史仍保留两段（ID 空位占位）", raw.count("<msg") == 2, raw)
    finally:
        await p.terminate()

async def case_response_finished_before_reload():
    print("\n[D] 流已结束但解析前热重载（ON_LLM_RESPONSE 之后）：共享 ctx 交接")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    shared_ctx = make_ctx(delivery, parser)
    old = make_plugin(delivery, parser, ctx=shared_ctx)
    old._install_early_sent_strip()
    release = asyncio.Event()
    release.set()
    ev = Ev("ev-after-response")
    sctx = main_mod.SendCtx(ev.sid, ev, ts)
    req = types.SimpleNamespace(__dict__={}, messages=[], system_prompt=[],
                                user_prompt=[], tool_set=None)
    req.__dict__["_accel_ctx"] = sctx
    try:
        resp = await old._make_engine(req).run(MidStreamClient(release), req)
        await old._remember_active_response(ev, resp)   # ON_LLM_RESPONSE（旧实例）
        check("流结束后两段都已抢发", adapter.sent == ["热重载前", "热重载后"],
              str(adapter.sent))

        await old.terminate()
        new = make_plugin(delivery, parser, ctx=shared_ctx)
        await new.initialize()
        check("★ 新实例 initialize 从共享 ctx 认领了在途响应",
              new._resp_by_sid.get(new._ckey(ev.sid, ev.event_id)) is resp
              and new._sent_ledger.get(new._ckey(ev.sid, ev.event_id)) == [A, B],
              f"ledger={new._sent_ledger}")
        check("认领后共享 ctx 交接槽已清理（无残留）",
              not hasattr(shared_ctx, "_kira_accelerator_handoff"))
        parsed = XMLOutputParser().parse(FULL, ts)
        await parsed.prepare()
        check("★ 解析不再重复投递（两段都跳过）", len(parsed.actions) == 0,
              f"actions={len(parsed.actions)}")
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 模型历史保留两段且 ID = [M1, M2]", ids == ["M1", "M2"], str(ids))
        check("实际投递仍为 A/B 各一次", adapter.sent == ["热重载前", "热重载后"],
              str(adapter.sent))
        await new.terminate()
    finally:
        try:
            await old.terminate()
        except Exception:
            pass

async def case_hot_config_disables_early_send():
    print("\n[F] 热配置关闭 early_send（流式中途）：新实例仍消费旧已发段")
    adapter = FakeAdapter()
    adapter.first = asyncio.Event()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    shared_ctx = make_ctx(delivery, parser)
    old = make_plugin(delivery, parser, ctx=shared_ctx)
    old._install_early_sent_strip()
    release = asyncio.Event()
    ev = Ev("ev-early-off")
    sctx = main_mod.SendCtx(ev.sid, ev, ts)
    req = types.SimpleNamespace(__dict__={}, messages=[], system_prompt=[],
                                user_prompt=[], tool_set=None)
    req.__dict__["_accel_ctx"] = sctx
    task = asyncio.create_task(old._make_engine(req).run(MidStreamClient(release), req))
    new = None
    try:
        await asyncio.wait_for(adapter.first.wait(), timeout=3)
        check("旧实例已发首段 A（无 resp 尚未完成）", adapter.sent == ["热重载前"],
              str(adapter.sent))
        await old.terminate()
        new = main_mod.AcceleratorPlugin(
            ctx=shared_ctx,
            cfg={"section_stream": {"early_send": False, "force_stream": True}})
        await new.initialize()
        key = new._ckey(ev.sid, ev.event_id)
        check("★ 新实例认领旧 ledgers（即使 resp 未完成、early_send 已关）",
              new._sent_ledger.get(key) == [A] and len(new._early_results.get(key) or []) == 1,
              f"ledger={new._sent_ledger.get(key)}")
        release.set()
        resp = await asyncio.wait_for(task, timeout=3)
        await new._remember_active_response(ev, resp)
        parsed = XMLOutputParser().parse(FULL, ts)
        await parsed.prepare()
        check("★ 仍安装去重解析层：只发剩余 B", len(parsed.actions) == 1,
              f"actions={len(parsed.actions)}")
        for action in parsed.actions:
            result = await delivery.send_message_chain(Session.from_sid(ev.sid), action)
            parsed.attach_message_id(action, result)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 最终 A/B 各一次、ID = [M1, M2]",
              adapter.sent == ["热重载前", "热重载后"] and ids == ["M1", "M2"],
              f"sent={adapter.sent} ids={ids}")
    finally:
        release.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        if new is not None:
            try:
                await new.terminate()
            except Exception:
                pass
        try:
            await old.terminate()
        except Exception:
            pass

async def case_handoff_expiry():
    print("\n[E] 停用/卸载后无新实例：交接槽 TTL 到期自动回收（无内存残留）")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    ctx = make_ctx(delivery, parser)
    p = make_plugin(delivery, parser, ctx=ctx)
    old_ttl = main_mod._HANDOFF_TTL
    main_mod._HANDOFF_TTL = 0.05
    try:
        ev = Ev("ev-expire")
        key = p._ckey(ev.sid, ev.event_id)
        resp = LLMResponse(A)
        resp.__dict__["_accel_early_sent_segments"] = [A]
        p._resp_by_sid[key] = resp
        p._sent_ledger[key] = [A]
        p._early_results[key] = [KiraIMSentResult(message_id="M1", ok=True)]
        await p.terminate()
        check("terminate 后交接槽写入共享 ctx",
              getattr(ctx, "_kira_accelerator_handoff", None) is not None)
        await asyncio.sleep(0.3)
        check("★ TTL 到期自动清空交接槽（无残留）",
              not hasattr(ctx, "_kira_accelerator_handoff"))
    finally:
        main_mod._HANDOFF_TTL = old_ttl

async def case_terminated_handler_race():
    print("\n[G] 旧实例已 terminate、处理器清理前收到旧响应：仍写交接槽")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    shared_ctx = make_ctx(delivery, parser)
    old = make_plugin(delivery, parser, ctx=shared_ctx)
    old._terminated = True
    ev = Ev("ev-term-handler")
    resp = LLMResponse(A)
    resp.__dict__["_accel_early_sent_segments"] = [A]
    await old._remember_active_response(ev, resp)
    check("终止旧实例的 ON_LLM_RESPONSE 仍写共享 ctx 交接槽",
          getattr(shared_ctx, "_kira_accelerator_handoff", None) is not None)
    new = make_plugin(delivery, parser, ctx=shared_ctx)
    await new.initialize()
    check("★ 新实例 initialize 认领到该响应台账",
          new._sent_ledger.get(new._ckey(ev.sid, ev.event_id)) == [A],
          str(new._sent_ledger.get(new._ckey(ev.sid, ev.event_id))))
    await new.terminate()
    try:
        await old.terminate()
    except Exception:
        pass

async def case_late_handoff_after_initialize():
    print("\n[H] 新实例已 initialize 之后才写入交接槽：解析前仍能认领")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    shared_ctx = make_ctx(delivery, parser)
    new = make_plugin(delivery, parser, ctx=shared_ctx)
    await new.initialize()
    old = make_plugin(delivery, parser, ctx=shared_ctx)
    old._terminated = True
    try:
        ev = Ev("ev-late-handoff")
        adapter.sent.append("热重载前")     # 模拟 A 已在旧实例抢发成功（M1）
        resp = LLMResponse(FULL)
        resp.__dict__["_accel_early_sent_segments"] = [A]
        resp.__dict__["_accel_early_sent_results"] = [KiraIMSentResult(message_id="M1", ok=True)]
        await old._remember_active_response(ev, resp)
        parsed = XMLOutputParser().parse(FULL, ts)
        await parsed.prepare()
        check("★ 解析前认领晚到的交接槽：只发剩余 B", len(parsed.actions) == 1,
              f"actions={len(parsed.actions)}")
        for action in parsed.actions:
            result = await delivery.send_message_chain(Session.from_sid(ev.sid), action)
            parsed.attach_message_id(action, result)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 晚到交接 ID 对位 = [M1, M2] 且实际只新增 B",
              ids == ["M1", "M2"] and adapter.sent == ["热重载前", "热重载后"],
              f"ids={ids} sent={adapter.sent}")
    finally:
        await new.terminate()
        try:
            await old.terminate()
        except Exception:
            pass

async def case_missing_marker_guards():
    print("\n[C] 无效 episode：空标记/无 event 不抛异常、不影响正常解析")
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    ts = TagSet()
    ts.register(TextTag)
    parser = XMLOutputParser()
    p = make_plugin(delivery, parser)
    p._install_early_sent_strip()
    ok = True
    try:
        ev = Ev("ev-empty")
        resp = LLMResponse(FULL)
        await p._remember_active_response(ev, resp)
        check("无已发标记时不伪造台账",
              not p._sent_ledger.get(p._ckey(ev.sid, ev.event_id)))
        await p._remember_active_response(None, resp)  # 不崩
    except Exception as e:  # noqa: BLE001
        ok = False
        print("      error:", type(e).__name__, e)
    check("无 event 时认领不抛异常", ok)
    await p.terminate()

async def main():
    print("=" * 66)
    print("热重载 / 热配置竞态回归（1.2.2）")
    print("=" * 66)
    await case_same_version_hot_config()
    await case_old_version_marker_only()
    await case_response_finished_before_reload()
    await case_handoff_expiry()
    await case_hot_config_disables_early_send()
    await case_terminated_handler_race()
    await case_late_handoff_after_initialize()
    await case_missing_marker_guards()
    print("\n" + "=" * 66)
    print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print("   ✗", f)
        sys.exit(1)
    print("🎉 全部通过 —— 热重载后不重复投递、ID 对位、历史完整")

asyncio.run(main())
