"""Ready-to-run interview demonstration, assembled from the generic Runtime."""
import math
import operator
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .runtime import Runtime
from .storage import Store
from .tools import Registry, Tool, ToolFailure, object_schema


OPERATIONS = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}


def calculate(args, context):
    try:
        number = OPERATIONS[args["op"]](args["a"], args["b"])
    except ZeroDivisionError:
        raise ToolFailure("除数不能为零。") from None
    if not math.isfinite(number):
        raise ToolFailure("计算结果超出数值范围。")
    return {"value": number}


def search_mock(weather, today):
    def search(args, context):
        query = args["query"].strip()
        if re.search("天气|下雨|weather|forecast", query, re.I):
            if weather == "missing" or not re.search("杭州|hangzhou", query, re.I):
                return {"mock": True, "matches": []}
            day = today if re.search("今天|today", query, re.I) else today + timedelta(days=1)
            return {"mock": True, "matches": [{"city": "杭州", "date": day.isoformat(),
                                                "weather": "小雨" if weather == "rain" else "晴",
                                                "rain": weather == "rain"}]}
        if re.search("周报|weekly", query, re.I):
            return {"mock": True, "matches": [{"template": "本周完成、下周计划、风险与需要的支持"}]}
        return {"mock": True, "matches": []}
    return search


def todo(args, context):
    db, session = context.transaction, context.session_id
    action = args["action"]
    if action == "list":
        status = args.get("status")
        where = "WHERE session_id=? AND (? IS NULL OR status=?)"
        filters = (session, status, status)
        rows = db.execute(f"SELECT id, title, status FROM todos {where} ORDER BY rowid LIMIT 20", filters)
        items = [{"todo_id": row["id"], "title": row["title"], "status": row["status"]} for row in rows]
        total = db.execute(f"SELECT COUNT(*) FROM todos {where}", filters).fetchone()[0]
        return {"items": items, "total": total, "filter": status}
    if action == "add":
        todo_id, title = uuid4().hex[:16], args["title"].strip()
        db.execute("INSERT INTO todos VALUES (?, ?, ?, 'open')", (todo_id, session, title))
        return {"todo_id": todo_id, "title": title, "status": "open", "changed": True}
    row = db.execute("SELECT title, status FROM todos WHERE session_id=? AND id=?",
                     (session, args["todo_id"])).fetchone()
    if row is None:
        raise ToolFailure("当前会话内查无该待办。")
    changed = row["status"] == "open"
    if changed:
        db.execute("UPDATE todos SET status='done' WHERE session_id=? AND id=?", (session, args["todo_id"]))
    return {"todo_id": args["todo_id"], "title": row["title"], "status": "done", "changed": changed}


def default_registry(weather="rain", today=None):
    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    registry = Registry()
    number = {"type": "number", "minimum": -1e100, "maximum": 1e100}
    text = {"type": "string", "minLength": 1, "maxLength": 160, "pattern": "\\S"}
    registry.register(Tool("calculator", "对两个数字做加减乘除。", object_schema({
        "op": {"type": "string", "enum": list(OPERATIONS)}, "a": number, "b": number}), calculate,
                           format_result=format_calculation))
    registry.register(Tool("search", "模拟搜索杭州天气或周报模板。查天气时 query 须包含城市和请求的日期用语。",
                           object_schema({"query": text}), search_mock(weather, today), format_result=format_search))
    registry.register(Tool("todo", "当前会话的待办。add 新增，list 查询，complete 按 ID 完成。", {"oneOf": [
        object_schema({"action": {"const": "add"}, "title": text}),
        object_schema({"action": {"const": "list"}}),
        object_schema({"action": {"const": "list"}, "status": {"type": "string", "enum": ["open", "done"]}}),
        object_schema({"action": {"const": "complete"}, "todo_id": {"type": "string", "maxLength": 32}}),
    ]}, todo, write=lambda args: args["action"] != "list", authorize=authorize_todo, prepare=prepare_todo,
        transactional=True, format_result=format_todo))
    return registry


WRITE_INTENT = {
    "add": re.compile(r"添加|新增|加个|记个|记一|记下|记得|记入|记录|列为|加到|安排|\badd\b", re.I),
    "complete": re.compile(r"标为完成|标记.{0,8}完成|设为完成|完成.{0,7}(?:待办|那条|这条)|把.{0,36}完成|\bcomplete\b", re.I),
}
NO_WRITE = re.compile(r"别(?:添加|新增|记|写|改|完成)|不要(?:添加|新增|记|写|改|完成)|不用(?:添加|新增|记|写|改|完成)|"
                      r"只(?:查询|读|看)|(?:仅|只)(?:查|问|了解)|^(?:请)?(?:解释|介绍|如何|怎样|为什么|什么是)")


def prepare_todo(context, args):
    if args["action"] == "add":
        return dict(args, title=args["title"].strip())
    if args["action"] == "list" and re.search("未完成|没做|没完成|unfinished", context.text, re.I):
        return dict(args, status="open")
    return args


def authorize_todo(context, args):
    action = args["action"]
    text = context.text
    if NO_WRITE.search(text) or not WRITE_INTENT[action].search(text):
        return "当前用户请求未明确授权此待办写入。"
    if action == "add" and re.search(r"如果|要是|若|\bif\b", text, re.I):
        searches = [receipt for receipt in context.receipts.values() if receipt["turn_id"] == context.turn_id
                    and receipt["tool"] == "search" and receipt["ok"]]
        if not re.search("下雨|有雨|rain", text, re.I) or not any(
            item.get("rain") is True for receipt in searches for item in receipt["data"]["matches"]
        ):
            return "当前轮次没有确认新增待办的条件。"
    if action == "complete" and re.search(r"那条|这条|刚才|that one", text, re.I):
        adds = [receipt for receipt in context.receipts.values() if receipt["tool"] == "todo" and receipt["ok"]
                and receipt.get("action") == "add"]
        if adds:
            last_turn = adds[-1]["turn_id"]
            candidates = {receipt["data"]["todo_id"] for receipt in adds if receipt["turn_id"] == last_turn}
            if candidates != {args["todo_id"]}:
                return "请先确认要完成哪一条待办。"
    return None


def format_calculation(receipt):
    return f"计算结果：{receipt['data']['value']}。"


def format_search(receipt):
    matches = receipt["data"]["matches"]
    if not matches:
        return "模拟搜索未找到结果，暂时无法确认。"
    match = matches[0]
    if "city" in match:
        return f"模拟天气：{match['city']} {match['date']} {match['weather']}。"
    return f"模拟周报模板：{match['template']}。"


def format_todo(receipt):
    data, action = receipt["data"], receipt["action"]
    if action == "add":
        return f"已添加待办「{data['title']}」。"
    if action == "complete":
        state = "已完成" if receipt["changed"] else "已经完成"
        return f"{state}待办「{data['title']}」。"
    labels = [f"「{item['title']}」{'已完成' if item['status'] == 'done' else '未完成'}" for item in data["items"]]
    category = {"open": "未完成待办", "done": "已完成待办"}.get(data.get("filter"), "待办")
    text = f"{category}：" + ("、".join(labels) if labels else f"当前会话暂无{category}") + "。"
    if data["total"] > len(labels):
        text += f"显示前 {len(labels)} 项，共 {data['total']} 项。"
    return text


def example_store(path):
    store = Store(path)
    with store.connect(True) as db:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        if "stale" not in columns:
            db.execute("ALTER TABLE sessions ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")
        db.execute("CREATE TABLE IF NOT EXISTS todos (id TEXT PRIMARY KEY, "
                   "session_id TEXT NOT NULL REFERENCES sessions(id), title TEXT NOT NULL, "
                   "status TEXT NOT NULL CHECK (status IN ('open','done')))")
        db.execute("CREATE INDEX IF NOT EXISTS todo_session ON todos(session_id, status)")
    return store


def pending_todo(db, session):
    return db.execute("SELECT title,COUNT(*) OVER () AS total FROM todos WHERE session_id=? AND status='open' "
                      "ORDER BY rowid LIMIT 1", (session,)).fetchone()


def observe_todo(db, session, receipt):
    changed = receipt and receipt["tool"] == "todo" and receipt["changed"]
    if changed or pending_todo(db, session) is None:
        db.execute("UPDATE sessions SET stale=0 WHERE id=?", (session,))
    else:
        db.execute("UPDATE sessions SET stale=MIN(stale+1,3) WHERE id=?", (session,))


def add_todo_reminder(db, session, answer):
    stale = db.execute("SELECT stale FROM sessions WHERE id=?", (session,)).fetchone()[0]
    pending = pending_todo(db, session)
    if pending is not None and stale >= 3:
        answer += f"\n\n待办提醒：你还有 {pending['total']} 项未完成待办，最早的一项是「{pending['title']}」。"
    if pending is None or stale >= 3:
        db.execute("UPDATE sessions SET stale=0 WHERE id=?", (session,))
    return answer


DEMO_INSTRUCTIONS = """历史事实用 history_evidence 和 profile_clues 回答。问之前提到的截止时间时不要查 todo.list，证据不足则请求补充。
用户明确询问当前待办才用 todo.list，查未完成项时传 status: open。用户只询问信息时不要写待办。
条件式写入先执行对应查询并核对条件。例如查天气后发现有雨才新增带伞待办。无匹配则引用搜索回执并结束。
询问之前查过的城市时可引用历史天气回执。问之前的计算结果时从 recent 找到准确回执。
计算器参数为 op、a、b。如果上一轮算得 42，本轮说把刚才的结果乘以 3，只执行 42×3，收到 126 就引用该回执结束。"""


def example_runtime(store, model, registry=None, **options):
    return Runtime(store, model, registry if registry is not None else default_registry(),
                   instructions=DEMO_INSTRUCTIONS, observe_response=observe_todo,
                   finalize_reply=add_todo_reminder, **options)
