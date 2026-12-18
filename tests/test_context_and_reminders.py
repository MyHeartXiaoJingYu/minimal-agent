import json
import sqlite3
import unittest

from agent.memory import Context, one_message
from agent.model import ModelError
from agent.storage import Store, encode
from tests.helpers import action, confirm_last, final
from tests.test_runtime import RuntimeFixture


class ContextAndReminderTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    async def seed_old_history(self):
        for text in ("周报截止时间是周五下午三点", "我把周报叫作小结", "聊太阳", "聊星星", "聊小鸟", "聊书籍", "聊音乐"):
            await self.run_script(text, final("收到。"))

    async def test_ctx01_ctx02_ctx03_recent_user_and_receipts(self):
        reply, _ = await self.run_script("查杭州明天天气", action("search", query="杭州明天天气"), confirm_last)
        receipt = self.store.turn_receipts(self.session, reply.turn_id)[0]
        reply, model = await self.run_script("刚才查哪个城市？", final("", receipt["receipt_id"]))
        self.assertIn("杭州", reply.text)
        self.assertEqual(reply.executions, 0)
        self.assertIn("查杭州明天天气", repr(model.calls[0]["recent"]))
        saved = await self.add()
        complete, model = await self.run_script("把刚才那条标为完成",
            action("todo", action="complete", todo_id=saved["data"]["todo_id"]), confirm_last)
        self.assertIn("已完成", complete.text)
        self.assertIn(saved["receipt_id"], repr(model.calls[0]["recent"]))
        await self.run_script("17加25", action("calculator", op="+", a=17, b=25), confirm_last)

        def use_previous(context):
            prior = [json.loads(row["content"]) for row in context["recent"] if row["role"] == "tool"]
            return action("calculator", op="*", a=prior[-1]["data"]["value"], b=3)
        reply, _ = await self.run_script("再乘以3", use_previous, confirm_last)
        self.assertIn("126", reply.text)

    async def test_ctx04_ctx07_ctx08_ctx09_exemption_budget_and_dedup(self):
        await self.seed_old_history()
        saved = await self.add()
        history = self.store.history(self.session)
        context = Context(prior=history, profile=self.store.profile(self.session),
                          text="之前的小结什么时候交", budget=10000)
        definitions = self.runtime(None).registry.definitions()
        initial, _ = context.messages(definitions, [], False)
        self.assertIn("周五下午三点", initial[-1]["content"])
        payload = json.loads(initial[-1]["content"])
        recent = payload["recent"]
        self.assertIn(saved["receipt_id"], repr(recent))
        payload["history_evidence"] = []
        payload["profile_clues"] = []
        payload["older_summary"] = []
        base = len(encode([initial[0], {"role": "user", "content": encode(payload)}]))
        context.budget = base
        constrained, _ = context.messages(definitions, [], False)
        current = json.loads(constrained[-1]["content"])
        self.assertEqual(current["recent"], recent)
        self.assertFalse(current["history_evidence"])
        self.assertEqual({one_message(row)["id"] for row in context.protected} & {item["id"] for item in context.hits}, set())
        self.assertIn("周五下午三点", repr(self.store.history(self.session)))
        stopped, model = await self.run_script("超长上下文", budget=500)
        self.assertEqual((stopped.reason, stopped.requests, model.calls), ("context_budget", 0, []))

    async def test_ctx05_current_todo_overrides_old_state(self):
        saved = await self.add()
        await self.run_script("这条带伞仍未完成", final("收到状态。"))
        await self.run_script("把带伞待办标为完成", action("todo", action="complete", todo_id=saved["data"]["todo_id"]), confirm_last)
        reply, _ = await self.run_script("还有没做的吗", action("todo", action="list"), confirm_last)
        self.assertIn("暂无未完成待办", reply.text)
        self.assertNotIn("带伞", reply.text)

    async def test_mem01_mem02_explicit_profile_transaction(self):
        await self.run_script("别人说我把周报叫作小结", final("我把周报叫作传闻"))
        self.assertEqual(self.store.profile(self.session), [])
        await self.run_script("我把周报叫作小结", final("收到"))
        self.assertEqual(self.store.profile(self.session)[0]["value"], "小结")
        with self.store.connect(True) as db:
            db.execute("CREATE TRIGGER profile_error BEFORE INSERT ON profile_facts BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.Error):
            await self.run_script("我把周报叫作周记", final("不会执行"))
        self.assertEqual(self.store.profile(self.session)[0]["value"], "小结")
        self.assertNotIn("周记", repr(self.store.history(self.session)))

    async def test_mem03_mem04_mem07_alias_retrieval_restart_and_isolation(self):
        await self.seed_old_history()

        def report(context):
            self.assertNotIn("三点", repr(context["recent"]) + repr(context["older_summary"]))
            for entry in context["history_evidence"]:
                if "周五下午三点" in entry["content"]:
                    return final("周五下午三点。")
            return final("信息不足，请补充线索。")

        reply, _ = await self.run_script("之前说的小结什么时候交", report)
        self.assertEqual(reply.text, "周五下午三点。")
        sources = self.store.trace("A", self.session, reply.turn_id)[0]["detail"]["hits"]
        self.assertTrue(sources)
        await self.run_script("我把周报叫作周记", final("收到"))
        self.store = Store(self.path)
        _, model = await self.run_script("之前的周记什么时候交", final("需要核对旧记录。"))
        self.assertEqual(model.calls[0]["profile_clues"][0]["value"], "周记")
        other = self.store.new_session("A", "isolated")
        reply, model = await self.run_script("之前说的小结什么时候交", report, session=other)
        self.assertIn("补充", reply.text)
        self.assertFalse(model.calls[0]["history_evidence"])

    async def test_mem05_mem06_mem08_recall_bound_and_no_extra_model_calls(self):
        for index in range(8):
            await self.run_script(f"周报历史条目{index}", final("我知道了"))
        _, model = await self.run_script("之前的周报，再算1+1", action("calculator", op="+", a=1, b=1), confirm_last)
        self.assertEqual(len(model.calls[0]["history_evidence"]), 3)
        self.assertEqual(model.calls[0]["history_evidence"], model.calls[1]["history_evidence"])
        self.assertEqual(len(model.calls), 2)
        _, model = await self.run_script("你好", final("你好"))
        self.assertFalse(model.calls[0]["history_evidence"])
        reply, model = await self.run_script("之前的银河之旅是什么", final("我无法确认，请提供线索。"))
        self.assertFalse(model.calls[0]["history_evidence"])
        self.assertIn("无法确认", reply.text)

    async def test_mem05_dates_and_old_tool_evidence(self):
        await self.run_script("周报 2026-12-01 截止下午三点", final("收到"))
        await self.run_script("周报 2026-12-02 截止下午四点", final("收到"))
        operation, _ = await self.run_script("算 24 加 18", action("calculator", op="+", a=24, b=18), confirm_last)
        saved = self.store.turn_receipts(self.session, operation.turn_id)[0]
        for word in ("晴", "河流", "书籍"):
            await self.run_script(word, final("收到"))
        _, model = await self.run_script("之前 2026-12-01 的周报几点交", final("下午三点"))
        sources = model.calls[0]["history_evidence"]
        self.assertTrue(any("下午三点" in row["content"] for row in sources))
        self.assertFalse(any("下午四点" in row["content"] for row in sources))
        reply, _ = await self.run_script("之前的计算结果是什么", final("", saved["receipt_id"]))
        self.assertIn(saved["receipt_id"], reply.text)
        self.assertIn("42", reply.text)

    async def test_rem01_rem02_rem03_rem08_periodic_reset_and_last_done(self):
        saved = await self.add()
        self.set_stale(0)
        for count in range(1, 7):
            reply, _ = await self.run_script("你好", final("你好"))
            self.assertEqual("待办提醒：" in reply.text, count in [3, 6])
        self.set_stale(2)
        reply, _ = await self.run_script("先算再添加待办 周报", action("calculator", op="+", a=1, b=1),
                                         action("todo", action="add", title="周报"), confirm_last)
        self.assertNotIn("待办提醒", reply.text)
        self.assertEqual(self.stale(), 1)
        with self.store.connect(True) as db:
            db.execute("UPDATE todos SET status='done' WHERE title='周报'")
        self.set_stale(2)
        reply, _ = await self.run_script("把待办标为完成", action("todo", action="complete", todo_id=saved["data"]["todo_id"]), confirm_last)
        self.assertNotIn("待办提醒", reply.text)
        self.assertEqual(self.stale(), 0)

    async def test_rem04_rem05_rem06_failed_responses_and_fallback(self):
        await self.add()
        timeout = ModelError("超时", transient=True)
        self.set_stale(2)
        reply, _ = await self.run_script("你好", timeout, timeout)
        self.assertNotIn("待办提醒", reply.text)
        self.assertEqual(self.stale(), 2)
        reply, _ = await self.run_script("计算", action("calculator", op="+", a=1, b=1), timeout, timeout)
        self.assertEqual(reply.text.count("待办提醒"), 1)
        self.assertEqual(self.stale(), 0)
        for response in ("bad", action("todo", action="list"), action("calculator", op="/", a=1, b=0)):
            self.set_stale(2)
            reply, _ = await self.run_script("继续", response, final("收到。"))
            self.assertEqual(reply.text.count("待办提醒"), 1)
        calc = action("calculator", op="+", a=1, b=1)
        reply, _ = await self.run_script("计算", calc, calc, calc, calc, confirm_last)
        self.assertEqual(reply.text.count("待办提醒"), 1)

    async def test_rem07_rem09_restart_and_atomic_reply(self):
        await self.add()
        self.set_stale(2)
        other = self.store.new_session("A", "另一个窗口")
        await self.run_script("你好", final("你好"), session=other)
        self.store = Store(self.path)
        reply, _ = await self.run_script("继续", final("继续"))
        self.assertIn("待办提醒", reply.text)
        self.set_stale(2)
        with self.store.connect(True) as db:
            db.execute("CREATE TRIGGER final_failure BEFORE INSERT ON messages WHEN NEW.role='assistant' "
                       "BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.Error):
            await self.run_script("继续", final("继续"))
        self.assertEqual(self.stale(), 3)

    async def test_obs02_obs03_tool_text_cannot_authorize_write_and_secrets_redacted(self):
        marker = "sensitive-test-value"
        result, model = await self.run_script("仅查天气 " + marker, action("search", query="杭州天气"),
            action("todo", action="add", title="无关条目"), confirm_last, secrets=(marker,))
        self.assertEqual(self.pending(), 0)
        self.assertNotIn(marker, repr(model.calls))
        self.assertNotIn(marker, repr(self.store.trace("A", self.session, result.turn_id)))
