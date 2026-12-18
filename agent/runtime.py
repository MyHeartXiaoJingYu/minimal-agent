import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from uuid import uuid4

from .memory import BudgetError, Context, profile_updates
from .model import ModelError
from .protocol import ProtocolError, parse, render_receipt, render_final
from .storage import encode
from .tools import ToolFailure, matches


MAX_REQUESTS = 6
WRITE_INTENT = {
    "add": re.compile(r"(?:添加|新增|加个|记个|记一|记下|记得|记入|记录|列为|加到|安排).{0,25}|\badd\b", re.I),
    "complete": re.compile(r"标为完成|标记.{0,8}完成|设为完成|完成.{0,7}(?:待办|那条|这条)|把.{0,36}完成|\bcomplete\b", re.I),
}
NO_WRITE = re.compile(r"别(?:添加|新增|记|写|改|完成)|不要(?:添加|新增|记|写|改|完成)|不用(?:添加|新增|记|写|改|完成)|"
                      r"只(?:查询|读|看)|(?:仅|只)(?:查|问|了解)|^(?:请)?(?:解释|介绍|如何|怎样|为什么|什么是)")


@dataclass(frozen=True)
class Reply:
    turn_id: str
    text: str
    reason: str
    requests: int
    executions: int


class Runtime:
    def __init__(self, store, model, registry, budget=18_000, recent_turns=2, secrets=()):
        self.store = store
        self.model = model
        self.registry = registry
        self.budget = budget
        self.recent_turns = recent_turns
        self.locks = {}
        self.secrets = tuple(secret for secret in secrets if len(secret) >= 8)

    def redact(self, value):
        for secret in self.secrets:
            value = value.replace(secret, "[已隐藏]")
        return value

    async def _heartbeat(self, turn):
        while True:
            await asyncio.sleep(self.store.lease_seconds / 4)
            self.store.heartbeat(turn)

    async def run(self, user, session, text):
        text = self.redact(text.strip())
        if not text or len(text) > 6000:
            raise ValueError("请输入 1 至 6000 个字符。")
        turn = self.store.enqueue(user, session)
        heartbeat = asyncio.create_task(self._heartbeat(turn))
        lock = self.locks.setdefault(session, asyncio.Lock())
        try:
            # A non-head entry must not hold the process-local lock.
            while not self.store.claim(session, turn):
                await asyncio.sleep(0.04)
            async with lock:
                return await self._run_claimed(session, turn, text)
        except BaseException:
            self.store.interrupt(turn)
            raise
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _run_claimed(self, session, turn, text):
        store = self.store
        store.begin(session, turn, text, profile_updates(text))
        context = Context(prior=store.history(session, turn), profile=store.profile(session), text=text,
                          budget=self.budget, recent_turns=self.recent_turns)
        if context.reason:
            store.log(turn, "memory", {"trigger": context.reason, "hits": [item["id"] for item in context.hits]})
        requests = executions = 0
        retried = corrected = False
        steps = []
        current = {}
        reason = "request_limit"
        explanation = "已达到模型调用上限。"
        while requests < MAX_REQUESTS:
            final_only = requests == MAX_REQUESTS - 1
            try:
                messages, provided = context.messages(self.registry.definitions(), steps, final_only)
            except BudgetError as error:
                reason, explanation = "context_budget", str(error)
                break
            requests += 1
            start = time.monotonic()
            try:
                raw = await self.model.complete(messages)
            except ModelError as error:
                store.log(turn, "model_error", {"request": requests, "error": self.redact(str(error)),
                                                  "duration_ms": round((time.monotonic() - start) * 1000)})
                if error.transient and not retried and not final_only:
                    retried = True
                    continue
                reason, explanation = "model_error", self.redact(str(error))
                break
            store.log(turn, "model_response", {"request": requests, "duration_ms": round((time.monotonic()-start)*1000)})
            try:
                response = parse(self.redact(raw) if isinstance(raw, str) else raw)
            except ProtocolError as error:
                self._count(session, turn)
                store.log(turn, "protocol_error", {"error": str(error), "request": requests})
                if not corrected and not final_only:
                    corrected = True
                    steps.append({"correction": str(error) + " 请返回约定 JSON。"})
                    continue
                reason, explanation = "protocol_error", str(error)
                break
            store.log(turn, "decision", {"request": requests, "type": response["type"],
                                           "summary": response["decision_summary"][:220]})
            if response["type"] == "final":
                self._count(session, turn)
                answer = render_final(response, provided, current)
                return Reply(turn, store.finish(session, turn, answer, "final"), "final", requests, executions)
            if final_only:
                self._count(session, turn)
                store.log(turn, "tool_rejected", {"reason": "final_only", "tool": response["name"][:80]})
                break
            receipt, executed = self._tool(session, turn, response, text, provided)
            executions += executed
            steps.append({"receipt": receipt})
            current[receipt["receipt_id"]] = receipt
        successful = [render_receipt(receipt) for receipt in current.values() if receipt["ok"]]
        answer = "\n".join([explanation, *successful])
        return Reply(turn, store.finish(session, turn, answer, reason), reason, requests, executions)

    def _count(self, session, turn):
        with self.store.connect(True) as db:
            self.store.active(db, turn)
            self.store.count_response(db, session)

    def _tool(self, session, turn, response, text, provided):
        name, args = response["name"], response["arguments"]
        action = args.get("action") if name == "todo" else None
        tool = self.registry.tools.get(name)
        error = None
        if name == "todo" and action == "list" and re.search("未完成|没做|没完成|unfinished", text, re.I):
            args = dict(args, status="open")
        if tool is None:
            error = "未知工具。"
        elif not matches(tool.schema, args):
            error = "参数不符合工具 Schema。"
        is_write = name == "todo" and isinstance(action, str) and action in WRITE_INTENT
        if is_write and error is None:
            error = self._write_error(action, args, text, provided, turn)
        write_key = None
        if is_write and error is None:
            normalized = dict(args)
            if action == "add":
                normalized["title"] = args["title"].strip()
            write_key = encode([name, sorted(normalized.items())])
        start = time.monotonic()
        executed = False
        receipt = {"receipt_id": uuid4().hex[:16], "turn_id": turn, "tool": name[:80],
                   "action": action if isinstance(action, str) else None, "changed": False, "ok": False}
        try:
            with self.store.connect(True) as db:
                self.store.active(db, turn)
                saved = db.execute("SELECT receipt FROM tool_runs WHERE turn_id=? AND write_key=?",
                                   (turn, write_key)).fetchone() if write_key else None
                if saved:
                    receipt = dict(json.loads(saved[0]), reused=True, changed=False)
                    self.store.count_response(db, session)
                    self.store.event(db, turn, "write_reused", {"receipt_id": receipt["receipt_id"], "tool": name})
                    return receipt, False
                if error is None:
                    executed = True
                    db.execute("SAVEPOINT tool_operation")
                    try:
                        data = tool.run(args, db, session)
                        receipt.update(ok=True, data=data, changed=bool(data.get("changed")))
                    except Exception as exc:
                        db.execute("ROLLBACK TO tool_operation")
                        error = str(exc) if isinstance(exc, ToolFailure) else "工具执行失败。"
                    db.execute("RELEASE tool_operation")
                if error is not None:
                    receipt["error"] = error
                db.execute("INSERT INTO tool_runs VALUES(?,?,?,?)",
                           (receipt["receipt_id"], turn, write_key if receipt["ok"] else None, encode(receipt)))
                db.execute("INSERT INTO messages(session_id,turn_id,role,content) VALUES(?,?,'tool',?)",
                           (session, turn, encode(receipt)))
                self.store.count_response(db, session, receipt["changed"])
                self.store.event(db, turn, "tool", {"tool": name[:80], "arguments": self.redact(repr(args))[:220],
                                                    "receipt_id": receipt["receipt_id"], "ok": receipt["ok"],
                                                    "executed": executed, "error": error,
                                                    "duration_ms": round((time.monotonic()-start)*1000)})
        except sqlite3.Error:
            self._count(session, turn)
            self.store.log(turn, "tool_error", {"tool": name[:80], "reason": "storage_rollback"})
            return {"receipt_id": receipt["receipt_id"], "turn_id": turn, "tool": name[:80],
                    "ok": False, "changed": False, "error": "操作未能保存。", "unconfirmed": True}, executed
        return receipt, executed

    @staticmethod
    def _write_error(action, args, text, provided, turn):
        if NO_WRITE.search(text) or not WRITE_INTENT[action].search(text):
            return "当前用户请求未明确授权此待办写入。"
        if action == "add" and re.search(r"如果|要是|若|\bif\b", text, re.I):
            current_search = [receipt for receipt in provided.values() if receipt.get("turn_id") == turn
                              and receipt["tool"] == "search" and receipt["ok"]]
            if not re.search("下雨|有雨|rain", text, re.I) or not any(
                item.get("rain") is True for receipt in current_search for item in receipt["data"]["matches"]
            ):
                return "当前轮次没有确认新增待办的条件。"
        if action == "complete" and re.search(r"那条|这条|刚才|that one", text, re.I):
            adds = [receipt for receipt in provided.values() if receipt["tool"] == "todo" and receipt["ok"]
                    and receipt.get("action") == "add"]
            if adds:
                last_turn = adds[-1]["turn_id"]
                candidates = {receipt["data"]["todo_id"] for receipt in adds if receipt["turn_id"] == last_turn}
                if candidates != {args["todo_id"]}:
                    return "请先确认要完成哪一条待办。"
        return None
