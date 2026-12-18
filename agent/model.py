import asyncio
import json
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ModelError(Exception):
    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str
    endpoint: str
    key: str = field(repr=False)
    timeout: float = 40

    @classmethod
    def load(cls, path: Path):
        env = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip().removeprefix("export ")
                key, sep, value = line.partition("=")
                if sep and not key.startswith("#"):
                    value = value.strip()
                    quoted = re.fullmatch(r"([\"'])(.*?)\1\s*(?:#.*)?", value)
                    env[key.strip().upper()] = quoted[2] if quoted else value.split(" #", 1)[0].strip()
        env.update({key.upper(): value for key, value in os.environ.items()})
        try:
            timeout = float(env.get("AGENT_MODEL_TIMEOUT", "40"))
            if not 1 <= timeout <= 120:
                raise ValueError
        except ValueError:
            raise ModelError("AGENT_MODEL_TIMEOUT 必须是 1 至 120 秒。") from None
        if env.get("DEEPSEEK_API_KEY"):
            base = env.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
            parts = urlsplit(base)
            if (parts.scheme != "https" or parts.netloc != "api.deepseek.com" or parts.query or parts.fragment
                    or parts.path not in ("", "/v1", "/chat/completions", "/v1/chat/completions")):
                raise ModelError("DEEPSEEK_BASE_URL 必须指向官方 HTTPS API。")
            endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
            return cls("deepseek", env.get("DEEPSEEK_MODEL", "deepseek-flash"),
                       endpoint, env["DEEPSEEK_API_KEY"], timeout)
        if env.get("SILICONFLOW_API_KEY"):
            return cls("siliconflow", env.get("SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V3.2"),
                       "https://api.siliconflow.cn/v1/chat/completions", env["SILICONFLOW_API_KEY"], timeout)
        raise ModelError("请在本地 .env 配置 DEEPSEEK_API_KEY 或 SILICONFLOW_API_KEY。")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ChatModel:
    def __init__(self, config: ModelConfig):
        self.config = config

    async def complete(self, messages):
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._request, messages), self.config.timeout + 1)
        except TimeoutError:
            raise ModelError("模型请求超时。", transient=True) from None

    def _request(self, messages):
        config = self.config
        body = {"model": config.model, "messages": messages, "temperature": 0,
                "max_tokens": 900, "response_format": {"type": "json_object"}, "stream": False}
        if config.provider == "deepseek":
            body["thinking"] = {"type": "disabled"}
        else:
            body["enable_thinking"] = False
        request = Request(config.endpoint, data=json.dumps(body).encode("utf-8"), method="POST",
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.key}"})
        try:
            with build_opener(NoRedirect).open(request, timeout=config.timeout) as response:
                payload = json.loads(response.read(1_000_001))
            content = payload["choices"][0]["message"]["content"]
            return content if isinstance(content, str) else ""
        except HTTPError as error:
            status = error.code
            error.close()
            hint = {401: " 请检查本地 API Key。", 402: " 请检查模型服务的余额或额度。",
                    403: " 请检查模型访问权限。"}.get(status, "")
            raise ModelError(f"模型接口返回 HTTP {status}。{hint}",
                             transient=status in (408, 429) or status >= 500) from None
        except (URLError, OSError, socket.timeout):
            raise ModelError("无法连接模型服务或请求超时。", transient=True) from None
        except (KeyError, ValueError, IndexError, TypeError):
            return ""
