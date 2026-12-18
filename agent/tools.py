import math
import operator
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def matches(schema, value):
    if "oneOf" in schema:
        return sum(matches(branch, value) for branch in schema["oneOf"]) == 1
    if "const" in schema:
        return value == schema["const"]
    kind = schema["type"]
    if kind == "object":
        return isinstance(value, dict) and set(value) == set(schema["required"]) and all(
            matches(rule, value[name]) for name, rule in schema["properties"].items())
    if kind == "string":
        return (isinstance(value, str) and bool(value.strip()) and len(value) <= schema.get("maxLength", 160)
                and ("enum" not in schema or value in schema["enum"]))
    if kind == "number":
        return type(value) in (int, float) and -1e100 <= value <= 1e100
    raise ValueError(f"Unsupported schema type: {kind}")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable


class Registry:
    def __init__(self):
        self.tools = {}

    def register(self, tool):
        if tool.name in self.tools:
            raise ValueError("Duplicate tool name")
        self.tools[tool.name] = tool

    def definitions(self):
        return [{"name": tool.name, "description": tool.description, "parameters": tool.schema}
                for tool in self.tools.values()]


class ToolFailure(Exception):
    pass


OPERATIONS = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}


def calculate(args, db, session):
    try:
        number = OPERATIONS[args["op"]](args["a"], args["b"])
    except ZeroDivisionError:
        raise ToolFailure("除数不能为零。") from None
    if not math.isfinite(number):
        raise ToolFailure("计算结果超出数值范围。")
    return {"value": number}


def search_mock(weather, today):
    def search(args, db, session):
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


def todo(args, db, session):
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
    text = {"type": "string", "minLength": 1, "maxLength": 160}
    registry.register(Tool("calculator", "对两个数字做加减乘除。", object_schema({
        "op": {"type": "string", "enum": list(OPERATIONS)}, "a": number, "b": number}), calculate))
    registry.register(Tool("search", "模拟搜索杭州天气或周报模板。查天气时 query 须包含城市和请求的日期用语。",
                           object_schema({"query": text}), search_mock(weather, today)))
    registry.register(Tool("todo", "当前会话的待办。add 新增，list 查询，complete 按 ID 完成。", {"oneOf": [
        object_schema({"action": {"const": "add"}, "title": text}),
        object_schema({"action": {"const": "list"}}),
        object_schema({"action": {"const": "list"}, "status": {"type": "string", "enum": ["open", "done"]}}),
        object_schema({"action": {"const": "complete"}, "todo_id": {"type": "string", "maxLength": 32}}),
    ]}, todo))
    return registry
