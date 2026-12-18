import json
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Callable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import RefResolutionError


def object_schema(properties, required=None):
    return {"type": "object", "properties": properties,
            "required": list(properties if required is None else required), "additionalProperties": False}


@dataclass(frozen=True)
class ToolContext:
    session_id: str
    turn_id: str
    text: str
    receipts: dict
    operation_key: str | None = None
    transaction: object = None


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable
    write: bool | Callable = False
    authorize: Callable | None = None
    prepare: Callable | None = None
    format_result: Callable | None = None
    transactional: bool = False


class ToolFailure(Exception):
    pass


def ensure_local_schema(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"} and isinstance(item, str) and not item.startswith("#"):
                raise ValueError("工具 Schema 仅支持文档内引用。")
            ensure_local_schema(item)
    elif isinstance(value, list):
        for item in value:
            ensure_local_schema(item)


class Registry:
    def __init__(self):
        self.tools = {}
        self._validators = {}

    def register(self, tool):
        if not tool.name or len(tool.name) > 80 or tool.name in self.tools:
            raise ValueError("工具名称为空、过长或已被注册。")
        ensure_local_schema(tool.schema)
        Draft202012Validator.check_schema(tool.schema)
        schema = deepcopy(tool.schema)
        self.tools[tool.name] = replace(tool, schema=schema)
        self._validators[tool.name] = Draft202012Validator(schema)

    def accepts(self, name, arguments):
        try:
            json.dumps(arguments, allow_nan=False)
            return isinstance(arguments, dict) and self._validators[name].is_valid(arguments)
        except (ValueError, TypeError, RefResolutionError, RecursionError):
            return False

    def definitions(self):
        return [{"name": tool.name, "description": tool.description, "parameters": deepcopy(tool.schema)}
                for tool in self.tools.values()]

    def format_result(self, receipt):
        tool = self.tools.get(receipt["tool"])
        return tool.format_result(receipt) if tool and tool.format_result else None
