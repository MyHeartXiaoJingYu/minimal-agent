import asyncio
import json
import time
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from inspect import isawaitable, iscoroutinefunction
from uuid import uuid4

from .memory import BudgetError, Context, profile_updates
from .model import ModelError
from .protocol import ProtocolError, parse, render_receipt, render_final
from .storage import ToolStorageError, encode
from .tools import ToolContext, ToolFailure


MAX_REQUESTS = 6


@dataclass(frozen=True)
class Reply:
    turn_id: str
    text: str
    reason: str
    requests: int
    executions: int


class Runtime:
    def __init__(self, store, model, registry, budget=18_000, recent_turns=2, secrets=(), *,
                 instructions="", observe_response=None, finalize_reply=None):
        self.store = store
        self.model = model
        self.registry = registry
        self.budget = budget
        self.recent_turns = recent_turns
        self.instructions = instructions
        self.observe_response = observe_response
        self.finalize_reply = finalize_reply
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
                          budget=self.budget, recent_turns=self.recent_turns, instructions=self.instructions)
        if context.reason:
            store.log(turn, "memory", {"trigger": context.reason, "hits": [item["id"] for item in context.hits]})
        requests = executions = 0
        retried = corrected = False
        steps = []
        current = {}
        uncertain_writes = {}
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
                answer = render_final(response, provided, current, self.registry.format_result)
                return Reply(turn, store.finish(session, turn, answer, "final", self.finalize_reply), "final", requests, executions)
            if final_only:
                self._count(session, turn)
                store.log(turn, "tool_rejected", {"reason": "final_only", "tool": response["name"][:80]})
                break
            receipt, executed = await self._tool(session, turn, response, text, provided, uncertain_writes)
            executions += executed
            steps.append({"receipt": receipt})
            current[receipt["receipt_id"]] = receipt
        successful = [render_receipt(receipt, format_result=self.registry.format_result) for receipt in current.values() if receipt["ok"]]
        answer = "\n".join([explanation, *successful])
        return Reply(turn, store.finish(session, turn, answer, reason, self.finalize_reply), reason, requests, executions)

    def _count(self, session, turn):
        self.store.observe_response(session, turn, self.observe_response)

    async def _tool(self, session, turn, response, text, provided, uncertain_writes):
        name, arguments = response["name"], response["arguments"]
        tool = self.registry.tools.get(name)
        context = ToolContext(session, turn, text, deepcopy(provided))
        receipt = {"receipt_id": uuid4().hex[:16], "turn_id": turn, "tool": name[:80],
                   "ok": False, "changed": False}
        started = time.monotonic()
        executed = False
        write_key = None
        local_call = None

        if tool is None:
            receipt["error"] = "未知工具。"
        elif not self.registry.accepts(name, arguments):
            receipt["error"] = "参数不符合工具 Schema。"
        else:
            try:
                if tool.prepare is not None:
                    arguments = tool.prepare(context, arguments)
                    if not self.registry.accepts(name, arguments):
                        raise ToolFailure("处理后的参数不符合工具 Schema。")
                action = arguments.get("action")
                if isinstance(action, str):
                    receipt["action"] = action
                write = tool.write(arguments) if callable(tool.write) else tool.write
                if write:
                    if tool.authorize is None:
                        raise ToolFailure("此写操作缺少授权策略。")
                    denial = tool.authorize(context, arguments)
                    if denial:
                        raise ToolFailure(denial)
                    write_key = json.dumps([name, arguments], ensure_ascii=False, sort_keys=True, allow_nan=False)
                    token = sha256(encode([session, turn, write_key]).encode("utf-8")).hexdigest()
                    context = replace(context, operation_key=token)
                    reused = self.store.reuse_tool(session, turn, write_key, self.observe_response)
                    if reused is not None:
                        return reused, False
                    if write_key in uncertain_writes:
                        pending = uncertain_writes[write_key]
                        self._count(session, turn)
                        self.store.log(turn, "write_pending", {"tool": name, "receipt_id": pending["receipt_id"]})
                        return pending, False
                if tool.transactional:
                    local_call = self._local_call(tool, context, arguments, write)
                else:
                    receipt.update(await self._invoke(tool, context, arguments, write))
                executed = True
            except ToolFailure as error:
                receipt["error"] = self.redact(str(error))
            except (ValueError, TypeError):
                receipt["error"] = "工具参数处理失败。"

        try:
            result = self.store.save_tool(
                session, turn, receipt, write_key=write_key, arguments=self.redact(repr(arguments))[:220],
                executed=executed, started=started, observer=self.observe_response, run_local=local_call,
            )
        except ToolStorageError:
            self._count(session, turn)
            self.store.log(turn, "tool_error", {"tool": name[:80], "reason": "storage_rollback"})
            receipt.pop("data", None)
            result = {**receipt, "ok": False, "changed": False, "error": "操作未能保存。", "unconfirmed": True}
            if executed and write_key is not None and local_call is None:
                uncertain_writes[write_key] = result
        return result, executed

    @staticmethod
    def _outcome(data, write):
        encode(data)
        changed = data.get("changed", write) if isinstance(data, dict) else write
        return {"ok": True, "data": data, "changed": bool(write and changed)}

    def _failure(self, error):
        return {"ok": False, "error": self.redact(str(error)) if isinstance(error, ToolFailure) else "工具执行失败。"}

    async def _invoke(self, tool, context, arguments, write):
        try:
            result = (tool.run(arguments, context) if iscoroutinefunction(tool.run)
                      else await asyncio.to_thread(tool.run, arguments, context))
            if isawaitable(result):
                result = await result
            return self._outcome(result, write)
        except Exception as error:
            return self._failure(error)

    def _local_call(self, tool, context, arguments, write):
        def call(transaction):
            try:
                data = tool.run(arguments, replace(context, transaction=transaction))
                if isawaitable(data):
                    if hasattr(data, "close"):
                        data.close()
                    raise ToolFailure("事务内工具必须同步执行。")
                return self._outcome(data, write)
            except Exception as error:
                return self._failure(error)
        return call
