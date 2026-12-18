import json
import re


class ProtocolError(Exception):
    pass


def parse(raw):
    try:
        item = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        raise ProtocolError("模型输出不是有效 JSON。") from None
    if not isinstance(item, dict) or not isinstance(item.get("decision_summary"), str):
        raise ProtocolError("响应必须带决策说明。")
    kind = item.get("type")
    if kind == "tool_call" and set(item) == {"type", "decision_summary", "name", "arguments"}:
        if isinstance(item["name"], str) and isinstance(item["arguments"], dict):
            return item
    if kind == "final" and set(item) <= {"type", "decision_summary", "answer", "results"}:
        results = item.get("results", [])
        if isinstance(item.get("answer"), str) and isinstance(results, list) and len(results) <= 12:
            if all(isinstance(ref, dict) and (
                (ref.get("kind") == "receipt" and set(ref) == {"kind", "receipt_id"}
                 and isinstance(ref["receipt_id"], str)) or ref == {"kind": "pending"}
            ) for ref in results) and (item["answer"].strip() or results):
                return item
    raise ProtocolError("响应必须是合法的 final 或单个 tool_call。")


RESULT_CLAIM = re.compile(
    r"(?:已|成功|刚刚|已经|帮你|为你).{0,10}(?:添加|新增|完成|写入|保存|记录|查到|计算)|"
    r"(?:添加|新增|记录|保存|写入|计算|查询|执行).{0,10}(?:成功|失败|完毕)|"
    r"(?:已标为|标记为|记下了|加好了)|"
    r"\b(?:added|completed|saved|created|calculated|found)\b", re.I)


def render_receipt(receipt, prior=False, format_result=None):
    if receipt.get("unconfirmed"):
        return "工具执行结果待确认。"
    if not receipt["ok"]:
        text = f"{receipt['tool']} 操作未成功：{receipt['error']}"
    else:
        text = format_result(receipt) if format_result else None
        if text is None:
            data = json.dumps(receipt.get("data"), ensure_ascii=False, separators=(",", ":"))
            text = f"{receipt['tool']} 结果：{data}"
    return f"{'历史结果：' if prior else ''}{text} [回执 {receipt['receipt_id']}]"

def render_final(item, provided, current, format_result=None):
    tool_answer = bool(current or item.get("results"))
    lines = []
    seen = set()
    unsupported = False
    for result in item.get("results", []):
        receipt_id = result.get("receipt_id")
        if receipt_id not in provided:
            unsupported = True
        elif receipt_id not in seen:
            lines.append(render_receipt(provided[receipt_id], prior=receipt_id not in current, format_result=format_result))
            seen.add(receipt_id)
    referenced_tools = {provided[receipt_id]["tool"] for receipt_id in seen}
    for receipt_id, receipt in current.items():
        if receipt_id not in seen and (not lines or receipt.get("changed") or (
            receipt["ok"] and receipt["tool"] not in referenced_tools
        )):
            lines.append(render_receipt(receipt, format_result=format_result))
            referenced_tools.add(receipt["tool"])
    if unsupported or (not lines and RESULT_CLAIM.search(item["answer"])):
        lines.append("工具执行结果待确认。")
    if lines:
        return "\n".join(lines)
    if tool_answer:
        return "工具执行结果待确认。"
    return item["answer"].strip()
