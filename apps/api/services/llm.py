"""模型接入配置与 OpenAI 兼容客户端。

配置文件位置（优先级从高到低）：
1. `SCILOOP_CONFIG_FILE` 环境变量指定的路径
2. `SCILOOP_DATA_DIR/config.json`（桌面版启动器会设置这个变量）
3. `%LOCALAPPDATA%\\SciAgent\\config.json`
4. 仓库根 `data/config.json`（源码运行）

结构：
    {
      "llm": {
        "base_url": "https://api.sensenova.cn/compatible-mode/v1",
        "api_key": "sk-...",
        "model": "SenseChat-5",
        "temperature": 0.3,
        "timeout_seconds": 60
      }
    }

红线：api_key 只落本地文件，**任何接口返回一律掩码**，日志与审计里不得出现明文。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "llm": {
        "base_url": "",
        "api_key": "",
        "model": "",
        "temperature": 0.3,
        "timeout_seconds": 60,
        # 重推理模型（如 qwen3.x-thinking）会把 max_tokens 全烧在思维链上，
        # 返回 content=""（finish_reason=length）。置 True 时在请求体带
        # chat_template_kwargs.enable_thinking=false，让模型直接给正文。
        "no_thinking": False,
    }
}


# ---------------------------------------------------------------- 路径
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    explicit = os.getenv("SCILOOP_DATA_DIR")
    if explicit:
        return Path(explicit)
    base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
    if base:
        return Path(base) / "SciAgent"
    return Path.home() / ".sciagent"


def config_path() -> Path:
    explicit = os.getenv("SCILOOP_CONFIG_FILE")
    if explicit:
        return Path(explicit)
    if os.getenv("SCILOOP_DATA_DIR"):
        return data_dir() / "config.json"
    local = data_dir() / "config.json"
    if local.parent.is_dir():
        return local
    return _repo_root() / "data" / "config.json"


def artifacts_dir() -> Path:
    """运行产物目录（review.md 等）；与数据库、配置同处数据目录。"""
    path = data_dir() / "artifacts"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------- 读写
def _merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _env_llm() -> dict[str, Any]:
    """环境变量里的一套模型配置（部署方注入，通常来自 .env）。"""
    return {
        "base_url": (os.getenv("SCILOOP_LLM_BASE_URL") or "").strip(),
        "model": (os.getenv("SCILOOP_LLM_MODEL") or "").strip(),
        "api_key": (os.getenv("SCILOOP_LLM_API_KEY")
                    or os.getenv("SHUSHENG_API_KEY") or "").strip(),
    }


def load_settings() -> dict[str, Any]:
    """加载模型配置。

    ★ 来源必须**整组一致**：base_url / model / api_key 三项要么都来自本地设置文件，
    要么都来自环境变量。历史上是「各自独立覆盖」，于是出现过
    `base_url` 取自 .env（书生）、`api_key` 取自 config.json（某用户的 DeepSeek key）
    的混搭组合，服务端报 `401 invalid_api_key`，看起来像"密钥失效"，
    实际是拿 A 家的钥匙开 B 家的门。

    优先级：本地设置文件齐了就整组用它（用户显式配置优先）；否则整组用环境变量；
    两边都不齐时按键补齐，但会把来源标记成 `mixed` 供 UI 提示。
    """
    path = config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    settings = _merge(DEFAULTS, data if isinstance(data, dict) else {})
    file_llm = dict(settings.get("llm") or {})
    env_llm = _env_llm()

    file_complete = bool(file_llm.get("base_url") and file_llm.get("model")
                         and file_llm.get("api_key"))
    env_complete = bool(env_llm["base_url"] and env_llm["model"] and env_llm["api_key"])

    if file_complete:
        source = "config"
        llm = file_llm
    elif env_complete:
        source = "env"
        llm = {**file_llm, **env_llm}          # 整组用 env
    else:
        # 两边都不完整：逐项补，但标记 mixed —— UI 要明确提示「配置不完整」
        llm = dict(file_llm)
        filled = 0
        for key in ("base_url", "model", "api_key"):
            if not llm.get(key) and env_llm.get(key):
                llm[key] = env_llm[key]
                filled += 1
        source = "mixed" if filled or (file_llm.get("api_key") or env_llm["api_key"]) else "none"

    raw_no_think = os.getenv("SCILOOP_LLM_NO_THINKING")
    if raw_no_think is not None:
        llm["no_thinking"] = raw_no_think.strip().lower() not in ("", "0", "false", "no", "off")

    settings["llm"] = llm
    settings["_source"] = source
    return settings


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    current = load_settings()
    merged = _merge(current, patch)
    merged.pop("_source", None)            # 内部标记，不落盘
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return merged


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:3]}{'*' * 6}{key[-4:]}"


def public_view(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """对外视图：key 永远掩码，并标明当前生效来源（config / env / mixed / none）。"""
    s = settings or load_settings()
    llm = dict(s.get("llm") or {})
    raw = str(llm.get("api_key") or "")
    source = str(s.get("_source") or "none")
    llm["api_key_masked"] = mask_key(raw)
    llm["api_key"] = ""  # 绝不回明文
    llm["configured"] = bool(raw and llm.get("base_url") and llm.get("model"))
    llm["source"] = source
    llm["source_label"] = {
        "config": "本地设置",
        "env": "内置配置（.env）",
        "mixed": "混合来源（配置不完整）",
        "none": "未配置",
    }.get(source, source)
    return {"llm": llm, "config_path": str(config_path())}


# ---------------------------------------------------------------- 客户端
class LLMError(RuntimeError):
    pass


def _friendly_http_error(code: int, detail: str, client: Any = None) -> str:
    """把服务端错误翻译成用户能照着做的中文提示，但保留原始信息便于排查。

    真实踩过的坑：`base_url` 来自 .env、`api_key` 来自本地设置文件，
    拿 A 家的 key 请求 B 家的接口 → 只看到一行 `401 invalid_api_key`，
    很容易误判成「密钥过期」。
    """
    host = ""
    try:
        host = client.base_url.split("//")[-1].split("/")[0] if client else ""
    except Exception:
        host = ""
    low = (detail or "").lower()
    where = f"（{host}）" if host else ""
    if code == 401:
        hint = f"API Key 无效或不被该服务接受{where}"
        if "invalid_api_key" in low or "invalid api key" in low:
            hint += ("：请确认「设置 → 模型配置」里的 Key 与接口地址属于同一家服务，"
                     "或改用内置配置（.env）")
        return f"{hint}。HTTP 401：{detail or ''}"[:400]
    if code == 404:
        return f"接口或模型不存在{where}：请检查 base_url 是否含 /v1、模型名是否可用。HTTP 404：{detail or ''}"[:400]
    if code == 403:
        return f"无权限访问{where}：Key 可能没有该模型权限。HTTP 403：{detail or ''}"[:400]
    if code == 429:
        return f"触发限流{where}：请稍后重试或降低并发。HTTP 429：{detail or ''}"[:400]
    return f"HTTP {code}：{detail or ''}"[:400]


class LLMClient:
    """最小可用的 OpenAI 兼容 chat/completions 客户端（纯标准库）。"""
    def __init__(self, base_url: str, api_key: str, model: str,
                 temperature: float = 0.3, timeout: int = 60,
                 no_thinking: bool = False) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.temperature = float(temperature or 0.3)
        self.timeout = int(timeout or 60)
        self.no_thinking = bool(no_thinking)

    @classmethod
    def from_settings(cls, settings: dict[str, Any] | None = None) -> "LLMClient | None":
        s = (settings or load_settings()).get("llm") or {}
        if not (s.get("base_url") and s.get("api_key") and s.get("model")):
            return None
        return cls(s["base_url"], s["api_key"], s["model"],
                   s.get("temperature", 0.3), s.get("timeout_seconds", 60),
                   bool(s.get("no_thinking", False)))

    @property
    def available(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def with_timeout(self, seconds: int) -> "LLMClient":
        """派生一个同配置但超时更长的客户端。

        长正文生成（整份文档/程序）常超过默认 60s，重试也只是重复超时；
        调用方按用途单独放宽，避免为了一个场景把全局超时调大到所有短请求。
        """
        return LLMClient(self.base_url, self.api_key, self.model,
                         self.temperature, seconds, self.no_thinking)

    # --------------------------------------------------------------
    def _build_body(self, messages: list[dict[str, str]], max_tokens: int,
                    use_no_thinking: bool) -> bytes:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if use_no_thinking:
            # Qwen 系重推理模型：关掉思维链，直接产出 content（否则 token 全烧在思考上）
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return json.dumps(body).encode("utf-8")

    def chat(self, messages: list[dict[str, str]], max_tokens: int = 900,
             attempts: int = 3) -> str:
        if not self.available:
            raise LLMError("模型未配置（需要 base_url / api_key / model）")

        url = f"{self.base_url}/chat/completions"
        # no_thinking 若被服务端拒绝（不认识 chat_template_kwargs 而返回 400），
        # 自动去掉该字段重试，兼容严格校验的 OpenAI 兼容 API。
        use_no_thinking = self.no_thinking
        total = max(1, int(attempts))

        last_exc: Exception | None = None
        for attempt in range(total):
            if attempt:
                # 退避：给限流/慢响应一点恢复时间（1s / 2s），并逐级放大 token 上限
                time.sleep(attempt)
            tokens = max_tokens if attempt == 0 else min(max_tokens + attempt * 512, 4096)
            req = urllib.request.Request(
                url, data=self._build_body(messages, tokens, use_no_thinking), method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("Authorization", f"Bearer {self.api_key}")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                choices = payload.get("choices") or []
                message = (choices[0].get("message") or {}) if choices else {}
                content = str(message.get("content") or "").strip()
                if content:
                    return content
                last_exc = LLMError("模型返回空内容（content 为空）")
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                last_exc = LLMError(_friendly_http_error(exc.code, detail, self))
                if exc.code == 400 and use_no_thinking:
                    use_no_thinking = False        # 服务端不认该字段 → 去掉重试
                    continue
                # 401/404/400 是配置错误，重试无意义；403/429/5xx 多为瞬时限流，继续重试
                if exc.code in (401, 404, 400):
                    raise last_exc from exc
            except urllib.error.URLError as exc:
                raise LLMError(f"网络不可达：{exc.reason}") from exc
            except Exception as exc:
                last_exc = exc
        raise LLMError(f"调用失败（已重试 {total} 次）：{type(last_exc).__name__} {last_exc}")
