import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

from agent.model import ModelError
from agent.examples import default_registry, example_runtime, example_store, pending_todo
from agent.storage import LeaseError, SessionError
from agent.tools import Tool
from tests.helpers import Script, action, confirm_last, final


class RuntimeFixture:
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.sqlite3"
        self.store = example_store(self.path)
        self.session = self.store.new_session("A", "test")

    def runtime(self, model, **options):
        tools = options.pop("registry", default_registry(today=date(2026, 12, 18)))
        return example_runtime(self.store, model, tools, **options)

    async def run_script(self, text, *steps, session=None, **options):
        model = Script(*steps)
        reply = await self.runtime(model, **options).run("A", session or self.session, text)
        return reply, model

    def pending(self):
        with self.store.connect() as db:
            row = pending_todo(db, self.session)
            return 0 if row is None else row["total"]

    def stale(self):
        with self.store.connect() as db:
            return db.execute("SELECT stale FROM sessions WHERE id=?", (self.session,)).fetchone()[0]

    async def add(self, title="带伞"):
        reply, _ = await self.run_script(f"添加待办{title}", action("todo", action="add", title=title), confirm_last)
        return self.store.turn_receipts(self.session, reply.turn_id)[0]

    def set_stale(self, value):
        with self.store.connect(True) as db:
            db.execute("UPDATE sessions SET stale=? WHERE id=?", (value, self.session))


class RuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_rt01_direct_and_registered_schemas(self):
        reply, model = await self.run_script("打招呼", final("你好"))
        self.assertEqual((reply.text, reply.requests, reply.executions), ("你好", 1, 0))
        self.assertEqual({tool['name'] for tool in model.calls[0]['tools']}, {"calculator", "search", "todo"})
        self.assertEqual(self.store.trace("A", self.session, reply.turn_id)[-1]["detail"]["reason"], "final")

    async def test_rt02_model_observes_intermediate_tool_result(self):
        def second(context):
            value = context["current_steps"][0]["receipt"]["data"]["value"]
            self.assertEqual(value, 42)
            return action("calculator", op="*", a=value, b=3)
        reply, model = await self.run_script("先 17+25 再乘 3", action("calculator", op="+", a=17, b=25), second, confirm_last)
        self.assertIn("126", reply.text)
        self.assertEqual(reply.executions, 2)
        self.assertEqual(model.calls[2]["current_steps"][-1]["receipt"]["data"]["value"], 126)

    async def test_rt03_json_correction_and_repeated_errors(self):
        for bad in ("not JSON", '{"type":"final"}', final("ignored").replace('"results": []', '"results": 2'), '[]'):
            with self.subTest(bad=bad):
                reply, model = await self.run_script("问好", bad, final("你好"))
                self.assertEqual((reply.text, reply.requests), ("你好", 2))
                self.assertIn("correction", model.calls[1]["current_steps"][0])
        reply, _ = await self.run_script("问好", "bad", "bad")
        self.assertEqual((reply.reason, reply.requests, reply.executions), ("protocol_error", 2, 0))

    async def test_rt04_unknown_and_invalid_tools(self):
        for request in (action("xyz"), action("calculator", op="**", a=2, b=2),
                        action("calculator", op="+", a=True, b=2), action("calculator", op="+", a="2", b=2),
                        action("calculator", op="+", b=2), action("todo", action="add", title=""),
                        action("todo", action="rename", title="新标题")):
            with self.subTest(request=request):
                reply, model = await self.run_script("计算", request, confirm_last)
                self.assertEqual(reply.executions, 0)
                self.assertFalse(model.calls[1]["current_steps"][0]["receipt"]["ok"])

    async def test_rt05_tool_failure_is_observed(self):
        def explode(args, context):
            raise RuntimeError("private stack")
        registry = default_registry()
        registry.register(Tool("broken", "test", {"type": "object", "properties": {}, "required": []}, explode))
        reply, model = await self.run_script("测试", action("broken"), confirm_last, registry=registry)
        self.assertEqual(reply.executions, 1)
        self.assertIn("工具执行失败", reply.text)
        self.assertNotIn("private stack", str(model.calls))

    async def test_rt06_limit_final_only(self):
        calc = action("calculator", op="+", a=1, b=2)
        reply, model = await self.run_script("计算", *([calc] * 6))
        self.assertTrue(model.calls[-1]["final_only"])
        self.assertEqual((reply.requests, reply.executions, reply.reason), (6, 5, "request_limit"))

    async def test_rt07_retry_and_correction_share_budget(self):
        calc = action("calculator", op="+", a=1, b=2)
        reply, _ = await self.run_script("计算", ModelError("超时", transient=True), "bad", calc, calc, calc, calc)
        self.assertEqual((reply.requests, reply.executions), (6, 3))

    async def test_rt08_retries_only_transient_once(self):
        timeout = ModelError("超时", transient=True)
        for script, expected in (((timeout, final("你好")), 2), ((timeout, timeout), 2), ((ModelError("HTTP 401"),), 1)):
            with self.subTest(expected=expected):
                reply, _ = await self.run_script("你好", *script)
                self.assertEqual(reply.requests, expected)

    async def test_rt09_render_success_and_failure_from_receipt(self):
        for op, expected in (("+", "计算结果：2"), ("/", "未成功")):
            reply, _ = await self.run_script("计算", action("calculator", op=op, a=2, b=0),
                                             lambda ctx: final("已添加假待办", ctx["current_steps"][0]["receipt"]["receipt_id"]))
            receipt = self.store.turn_receipts(self.session, reply.turn_id)[0]
            self.assertIn(expected, reply.text)
            self.assertIn(receipt["receipt_id"], reply.text)
            self.assertNotIn("假待办", reply.text)

    async def test_rt10_no_receipt_false_claim_and_foreign_receipt(self):
        foreign = self.store.new_session("A", "foreign")
        added, _ = await self.run_script("添加待办 外部", action("todo", action="add", title="外部"), confirm_last, session=foreign)
        other_id = self.store.turn_receipts(foreign, added.turn_id)[0]["receipt_id"]
        for outcome in (final("已添加待办带伞"), final("", "made-up"), final("", other_id)):
            reply, _ = await self.run_script("添加待办带伞", outcome)
            self.assertIn("待确认", reply.text)
            self.assertNotIn("已添加", reply.text)
        self.assertEqual(self.pending(), 0)

    async def test_rt11_history_receipts_and_post_write_fallback(self):
        saved = await self.add()
        reply, _ = await self.run_script("刚才那个工具的结果", final("", saved["receipt_id"]))
        self.assertIn("历史结果", reply.text)
        self.assertIn(saved["receipt_id"], reply.text)
        reply, _ = await self.run_script("添加待办 周报", action("todo", action="add", title="周报"),
                                         ModelError("超时", transient=True), ModelError("超时", transient=True))
        self.assertIn("已添加待办「周报」", reply.text)
        self.assertIn(self.store.turn_receipts(self.session, reply.turn_id)[0]["receipt_id"], reply.text)
        self.assertEqual(self.pending(), 2)

    async def test_tl02_add_sub_multiply_divide_and_zero(self):
        for op, a, b, expected in (("+", 17, 25, 42), ("-", 17, 25, -8), ("*", -2, 3, -6), ("/", 9, 2, 4.5)):
            with self.subTest(op=op):
                reply, _ = await self.run_script("计算", action("calculator", op=op, a=a, b=b), confirm_last)
                self.assertEqual(self.store.turn_receipts(self.session, reply.turn_id)[0]["data"]["value"], expected)
        reply, _ = await self.run_script("计算", action("calculator", op="/", a=1, b=0), confirm_last)
        self.assertIn("除数不能为零", reply.text)

    async def test_tl04_search_fixture_matrix(self):
        for weather, query, expected in (("rain", "杭州明天天气", "小雨"), ("clear", "杭州明天天气", "晴"),
                                         ("missing", "杭州明天天气", "未找到"), ("rain", "周报模板", "下周计划"),
                                         ("rain", "无关的查询", "未找到")):
            with self.subTest(weather=weather, query=query):
                reply, _ = await self.run_script(query, action("search", query=query), confirm_last,
                                                 registry=default_registry(weather, date(2026, 12, 18)))
                self.assertIn(expected, reply.text)
                self.assertIn("模拟", reply.text)

    async def test_tl05_todo_lifecycle_and_unknown_id(self):
        added = await self.add()
        identifier = added["data"]["todo_id"]
        for expected in (True, False):
            reply, _ = await self.run_script("把带伞标为完成", action("todo", action="complete", todo_id=identifier), confirm_last)
            self.assertEqual(self.store.turn_receipts(self.session, reply.turn_id)[0]["changed"], expected)
        for identifier, expected in ((identifier, "已经完成"), ("unknown", "查无")):
            reply, _ = await self.run_script("把待办标为完成", action("todo", action="complete", todo_id=identifier), confirm_last)
            self.assertIn(expected, reply.text)
        reply, _ = await self.run_script("还有哪些待办", action("todo", action="list"), confirm_last)
        self.assertIn("带伞」已完成", reply.text)

    async def test_ses01_02_03_separation_reopen_and_ownership(self):
        await self.add()
        foreign = self.store.new_session("A", "周报会话")
        await self.run_script("添加待办 周报", action("todo", action="add", title="周报"), confirm_last, session=foreign)
        self.store = example_store(self.path)
        reply, model = await self.run_script("查待办", action("todo", action="list"), confirm_last, session=foreign)
        self.assertIn("周报", reply.text)
        self.assertNotIn("带伞", repr(model.calls))
        with self.assertRaises(SessionError):
            await self.runtime(Script()).run("B", foreign, "查看待办")
        with self.assertRaises(SessionError):
            self.store.trace("B", foreign)
        self.assertEqual(len(self.store.sessions("A")), 2)

    async def test_ses04_transaction_rolls_back_todo_and_confirmation(self):
        with self.store.connect(True) as db:
            db.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON tool_runs BEGIN SELECT RAISE(ABORT,'fixture'); END")
        reply, _ = await self.run_script("添加待办 带伞", action("todo", action="add", title="带伞"), confirm_last)
        self.assertIn("待确认", reply.text)
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.store.turn_receipts(self.session, reply.turn_id), [])

    async def test_ses07_foreign_todo_id_or_session_parameter_cannot_write(self):
        saved = await self.add()
        other = self.store.new_session("A", "other")
        for args in ({"todo_id": saved["data"]["todo_id"]}, {"todo_id": saved["data"]["todo_id"], "session_id": self.session}):
            reply, _ = await self.run_script("把待办标为完成", action("todo", action="complete", **args), confirm_last, session=other)
            self.assertIn("未成功", reply.text)
        self.assertEqual(self.pending(), 1)

    async def test_ses06_08_queue_order_reloads_latest_and_allows_other_session(self):
        started, release = asyncio.Event(), asyncio.Event()
        session = self.session

        class Slow:
            async def complete(self, messages):
                started.set()
                await release.wait()
                return final("第一个已结束")

        first_runtime = self.runtime(Slow())
        second_model = Script(final("第二个"))
        second_runtime = self.runtime(second_model)
        first = asyncio.create_task(first_runtime.run("A", session, "第一条用户消息"))
        await started.wait()
        second = asyncio.create_task(second_runtime.run("A", session, "第二条用户消息"))
        try:
            other = self.store.new_session("A", "other")
            independent, _ = await asyncio.wait_for(self.run_script("另一会话", final("继续"), session=other), 2)
            self.assertEqual(independent.text, "继续")
            self.assertFalse(second_model.calls)
        finally:
            release.set()
            await asyncio.gather(first, second)
        self.assertIn("第一个已结束", repr(second_model.calls[0]["recent"]))

    async def test_ses09_ses10_rem10_duplicate_is_idempotent_per_turn(self):
        duplicate = action("todo", action="add", title="带伞")
        reply, model = await self.run_script("添加待办 带伞", duplicate, duplicate, confirm_last)
        receipts = self.store.turn_receipts(self.session, reply.turn_id)
        self.assertEqual(len(receipts), 1)
        replay = model.calls[2]["current_steps"][-1]["receipt"]
        self.assertEqual(replay["receipt_id"], receipts[0]["receipt_id"])
        self.assertTrue(replay["reused"])
        self.assertFalse(replay["changed"])
        self.assertEqual((reply.executions, self.stale(), self.pending()), (1, 2, 1))
        await self.add()
        self.assertEqual(self.pending(), 2)

    async def test_ses11_expired_turn_cannot_write(self):
        abandoned = self.store.enqueue("A", self.session)
        self.assertTrue(self.store.claim(self.session, abandoned))
        with self.store.connect(True) as db:
            db.execute("UPDATE turns SET expires=? WHERE id=?", (time.time()-1, abandoned))
        reply, _ = await self.run_script("继续", final("已继续"))
        self.assertEqual(reply.text, "已继续")
        with self.assertRaises(LeaseError):
            self.store.begin(self.session, abandoned, "迟到", [])

    async def test_ses10_failed_write_retry_then_reuses_committed_result(self):
        registry = default_registry()
        original = registry.tools["todo"]
        attempts = []

        def fail_first(args, context):
            data = original.run(args, context)
            attempts.append(data)
            if len(attempts) == 1:
                raise RuntimeError("injected after write, before commit")
            return data

        registry.tools["todo"] = replace(original, run=fail_first)
        add = action("todo", action="add", title="带伞")
        reply, model = await self.run_script("添加待办带伞", add, add, add, confirm_last, registry=registry)
        self.assertEqual((reply.executions, self.pending()), (2, 1))
        first, second, third = [step["receipt"] for step in model.calls[-1]["current_steps"]]
        self.assertFalse(first["ok"])
        self.assertTrue(second["changed"])
        self.assertFalse(third["changed"])
        self.assertEqual(second["receipt_id"], third["receipt_id"])

    async def test_ctx06_preserves_result_through_model_correction(self):
        calc = action("calculator", op="+", a=20, b=22)
        reply, model = await self.run_script("先加再计算", calc, "invalid", confirm_last_result)
        self.assertIn("42", reply.text)
        self.assertEqual(model.calls[-1]["current_steps"][0]["receipt"]["data"]["value"], 42)
        self.assertIn("correction", model.calls[-1]["current_steps"][1])


def confirm_last_result(context):
    receipt = next(step["receipt"] for step in reversed(context["current_steps"]) if "receipt" in step)
    return final("", receipt["receipt_id"])
