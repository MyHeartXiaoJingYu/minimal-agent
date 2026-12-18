import asyncio
import tempfile
import unittest
from pathlib import Path

from agent.runtime import Runtime
from agent.storage import Store
from agent.tools import Registry, Tool, object_schema
from tests.helpers import Script, action, confirm_last, final


def install_notes(store):
    with store.connect(True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS notes (session_id TEXT NOT NULL, body TEXT NOT NULL)")


def replacement_registry():
    registry = Registry()
    registry.register(Tool("word_count", "统计一段文本的词数。", object_schema({"text": {"type": "string"}}),
                           lambda args, ctx: {"words": len(args["text"].split())}))

    async def sort(args, ctx):
        descending = args.get("options", {}).get("descending", False)
        return sorted(args["items"], reverse=descending)

    registry.register(Tool("sort_numbers", "排序数字数组。", object_schema({
        "items": {"type": "array", "items": {"type": "number"}},
        "options": object_schema({"descending": {"type": "boolean"}}),
    }, required=["items"]), sort))

    def save(args, ctx):
        ctx.transaction.execute("INSERT INTO notes VALUES (?,?)", (ctx.session_id, args["body"]))
        return {"saved": args["body"], "changed": True}

    def authorize(ctx, args):
        if ctx.text.startswith("保存便签") and args["body"] in ctx.text:
            return None
        return "需要用户明确允许保存指定便签。"

    registry.register(Tool("save_note", "把正文保存到当前会话的便签。", object_schema({
        "body": {"type": "string", "minLength": 1},
        "meta": {"type": "object"},
    }, required=["body"]), save, write=True, authorize=authorize, transactional=True))
    return registry


class GenericRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "generic.sqlite3")
        self.one = self.store.new_session("local", "first")
        self.two = self.store.new_session("local", "second")
        self.registry = replacement_registry()

    async def test_full_replacement_schema_results_and_neutral_context(self):
        def results(ctx):
            receipts = [step["receipt"] for step in ctx["current_steps"]]
            self.assertEqual([item["data"] for item in receipts], [{"words": 2}, [1, 2, 3]])
            return final("", *(item["receipt_id"] for item in receipts))

        model = Script(action("word_count", text="hello agent"), action("sort_numbers", items=[3, 1, 2]), results)
        reply = await Runtime(self.store, model, self.registry).run("local", self.one, "统计词数并排序")
        self.assertEqual(reply.executions, 2)
        self.assertIn('{"words":2}', reply.text)
        self.assertIn('[1,2,3]', reply.text)
        self.assertEqual({tool["name"] for tool in model.calls[0]["tools"]}, {"word_count", "sort_numbers", "save_note"})
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='todos'").fetchone())
            self.assertNotIn("stale", {row["name"] for row in db.execute("PRAGMA table_info(sessions)")})

    async def test_nested_validation_reports_error_and_can_recover(self):
        model = Script(action("sort_numbers", items=["3", 1]),
                       action("sort_numbers", items=[2, 3], options={"descending": True}), confirm_last)
        reply = await Runtime(self.store, model, self.registry).run("local", self.one, "降序")
        self.assertEqual(reply.executions, 1)
        self.assertIn("参数不符合", model.calls[1]["current_steps"][0]["receipt"]["error"])
        self.assertIn("[3,2]", reply.text)

    async def test_registered_write_authorization_dedup_and_session_isolation(self):
        install_notes(self.store)
        request = action("save_note", body="sample", meta={"b": 2, "a": 1})
        repeated = action("save_note", meta={"a": 1, "b": 2}, body="sample")
        model = Script(request, repeated, confirm_last)
        reply = await Runtime(self.store, model, self.registry).run("local", self.one, "保存便签 sample")
        initial, reuse = [step["receipt"] for step in model.calls[2]["current_steps"]]
        self.assertEqual(reply.executions, 1)
        self.assertEqual(initial["receipt_id"], reuse["receipt_id"])
        self.assertTrue(reuse["reused"])
        self.assertIn('"saved":"sample"', reply.text)
        denied = await Runtime(self.store, Script(request, confirm_last), self.registry).run(
            "local", self.one, "只读便签 sample")
        self.assertEqual(denied.executions, 0)
        other_model = Script(request, confirm_last)
        another = await Runtime(self.store, other_model, self.registry).run("local", self.two, "保存便签 sample")
        self.assertEqual(another.executions, 1)
        self.assertEqual(other_model.calls[0]["recent"], [])
        self.assertNotEqual(initial["receipt_id"], self.store.turn_receipts(self.two, another.turn_id)[0]["receipt_id"])
        with self.store.connect() as db:
            rows = db.execute("SELECT session_id, COUNT(*) FROM notes GROUP BY session_id").fetchall()
        self.assertEqual(dict(rows), {self.one: 1, self.two: 1})

    async def test_async_tool_runs_without_hold_on_sqlite_write(self):
        ready, release = asyncio.Event(), asyncio.Event()

        async def wait(args, ctx):
            ready.set()
            await release.wait()
            return "ready"

        self.registry.register(Tool("wait_for_sample", "Wait for synthetic data", object_schema({}), wait))
        pending = asyncio.create_task(Runtime(self.store, Script(action("wait_for_sample"), confirm_last), self.registry)
                                      .run("local", self.one, "开始等待"))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            other = await asyncio.wait_for(Runtime(self.store, Script(final("继续")), self.registry)
                                           .run("local", self.two, "继续"), 2)
            self.assertEqual(other.text, "继续")
        finally:
            release.set()
            await pending

    async def test_unconfigured_write_policy_fails_closed(self):
        self.registry.register(Tool("write_without_policy", "Test tool", object_schema({}),
                                    lambda args, ctx: self.fail("Unauthorized handler executed"), write=True))
        reply = await Runtime(self.store, Script(action("write_without_policy"), confirm_last), self.registry).run(
            "local", self.one, "写入")
        self.assertEqual(reply.executions, 0)
        self.assertIn("缺少授权策略", reply.text)

    async def test_external_write_is_not_repeated_when_receipt_commit_fails(self):
        calls = []

        async def send_sample(args, ctx):
            calls.append(ctx.operation_key)
            return {"changed": True}

        self.registry.register(Tool("send_sample", "Send a synthetic fixture", object_schema({}),
                                    send_sample, write=True, authorize=lambda ctx, args: None))
        with self.store.connect(True) as db:
            db.execute("CREATE TRIGGER lose_receipt BEFORE INSERT ON tool_runs BEGIN SELECT RAISE(ABORT,'fixture'); END")
        action_json = action("send_sample")
        model = Script(action_json, action_json, confirm_last)
        reply = await Runtime(self.store, model, self.registry).run("local", self.one, "确认发送样例")
        self.assertEqual((len(calls), reply.executions), (1, 1))
        self.assertTrue(calls[0])
        self.assertIn("待确认", reply.text)
