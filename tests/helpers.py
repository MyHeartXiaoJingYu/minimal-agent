import json


def final(answer="", *ids):
    return json.dumps({"type": "final", "decision_summary": "结束", "answer": answer,
                       "results": [{"kind": "receipt", "receipt_id": item} for item in ids]}, ensure_ascii=False)


def action(name, **arguments):
    return json.dumps({"type": "tool_call", "decision_summary": "使用工具", "name": name,
                       "arguments": arguments}, ensure_ascii=False)


def confirm_last(context):
    return final("", context["current_steps"][-1]["receipt"]["receipt_id"])


class Script:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    async def complete(self, messages):
        context = json.loads(messages[-1]["content"])
        self.calls.append(context)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step(context) if callable(step) else step
