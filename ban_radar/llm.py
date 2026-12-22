"""Local LLM gateway client (OpenAI-compatible) with model-picking and JSON repair.

Design rules, learned from `erika-intel` and verified against this gateway:

  * **Never evict a model for this job.** Classification is a background task;
    it must not push a model off the GPU someone is using. So we prefer models
    that `/v1/models` reports as already loaded, and only fall back to loading
    one when `classify.llm.allow_model_load` is true.
  * **Thinking off.** `chat_template_kwargs.enable_thinking=false` cut a 5-post
    batch from 6.0 s to 2.0 s on this box with identical JSON quality.
  * **JSON repair.** Models wrap output in ```json fences and occasionally emit
    trailing prose; we extract the first balanced JSON value and validate.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.IGNORECASE)


class LLMError(RuntimeError):
    """Raised when the gateway cannot serve a classification request."""


@dataclass
class LLMClient:
    """Minimal, dependency-free OpenAI-compatible chat client."""

    base_url: str = "http://127.0.0.1:8100"
    token: str = ""
    model: str = ""
    fallback_models: list[str] = field(default_factory=list)
    allow_model_load: bool = False
    require_loaded: bool = True
    temperature: float = 0.0
    max_tokens: int = 3000
    timeout: int = 180
    disable_thinking: bool = True

    # ------------------------------------------------------------------
    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "LLMClient":
        section = dict((cfg.get("classify") or {}).get("llm") or {})
        token = (
            os.environ.get("LLM_GATEWAY_TOKEN")
            or _read_token_file("~/.config/llm-gateway/pi.token")
            or _read_token_file("~/.config/llm-gateway/admin.token")
        )
        return cls(
            base_url=(os.environ.get("LLM_GATEWAY_URL") or section.get("gateway_url") or "http://127.0.0.1:8100").rstrip("/"),
            token=token,
            model=str(section.get("model") or ""),
            fallback_models=[str(m) for m in (section.get("fallback_models") or [])],
            allow_model_load=bool(section.get("allow_model_load", False)),
            require_loaded=bool(section.get("require_loaded", True)),
            temperature=float(section.get("temperature", 0.0)),
            max_tokens=int(section.get("max_tokens", 3000)),
            timeout=int(section.get("timeout", 180)),
            disable_thinking=bool(section.get("disable_thinking", True)),
        )

    @property
    def configured(self) -> bool:
        return bool(self.model)

    # ------------------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        """Model catalog. Prefers the gateway's rich `/llms.txt?format=json`
        (which carries `capabilities` + `loaded`); falls back to standard
        `/v1/models`, whose entries omit capabilities on this gateway.
        """
        try:
            payload = self._request("GET", "/llms.txt?format=json")
            models = payload.get("models") if isinstance(payload, dict) else None
            if isinstance(models, list) and models:
                return [m for m in models if isinstance(m, dict)]
        except LLMError:
            pass
        payload = self._request("GET", "/v1/models")
        data = payload.get("data") if isinstance(payload, dict) else None
        return [m for m in (data or []) if isinstance(m, dict)]

    def pick_model(self) -> str:
        """Choose a model that is safe to use right now (see module docstring)."""
        candidates = [self.model] + list(self.fallback_models) if self.model else list(self.fallback_models)
        try:
            models = self.list_models()
        except LLMError:
            # Gateway unreachable or unauthenticated: fall back to config only if
            # we are explicitly allowed to load whatever we ask for.
            return self.model if (self.allow_model_load or not self.require_loaded) else ""
        by_id: dict[str, dict[str, Any]] = {}
        for entry in models:
            mid = str(entry.get("id") or "")
            if mid:
                by_id[mid] = entry
        for mid in candidates:
            entry = by_id.get(mid)
            if entry is None:
                # Unknown id -> not configured on the gateway at all; only the
                # configured default may be loaded on demand.
                if self.allow_model_load and mid == self.model:
                    return mid
                continue
            if not _chat_capable(entry):
                continue
            if bool(entry.get("loaded")) or self.allow_model_load or not self.require_loaded:
                return mid
        return ""


    # ------------------------------------------------------------------
    def chat(self, system: str, user: str, model: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if self.disable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        payload = self._request("POST", "/v1/chat/completions", body)
        try:
            choice = payload["choices"][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected gateway response: {str(payload)[:200]}") from exc
        message = choice.get("message") or {}
        content = message.get("content") or ""
        usage = payload.get("usage") or {}
        return {
            "content": content,
            "model": str(payload.get("model") or model),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "finish_reason": str(choice.get("finish_reason") or ""),
        }

    # ------------------------------------------------------------------
    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base_url + path
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"

        last_error = ""
        for attempt in range(3):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                last_error = f"HTTP {exc.code}: {detail}"
                if exc.code in (408, 429, 500, 502, 503, 504):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMError(last_error) from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(1.0 * (attempt + 1))
        raise LLMError(f"gateway request failed after retries: {last_error}")


def _read_token_file(relative: str) -> str:
    path = Path(relative).expanduser()
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ""


# ---------------------------------------------------------------------------
# JSON extraction / repair
# ---------------------------------------------------------------------------
def extract_json_array(text: str) -> list[Any] | None:
    """Pull the first JSON array out of a model response, tolerating fences/prose."""
    if not text:
        return None
    candidates: list[str] = []
    for match in FENCE_RE.finditer(text):
        candidates.append(match.group(1))
    candidates.append(text)
    for candidate in candidates:
        candidate = candidate.strip()
        start = candidate.find("[")
        if start == -1:
            continue
        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(candidate)):
            ch = candidate[idx]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    chunk = candidate[start : idx + 1]
                    try:
                        parsed = json.loads(chunk)
                    except json.JSONDecodeError:
                        break
                    # The contract is one object per post, so a balanced bracket
                    # that does not yield objects is *not* our answer — it is a
                    # nested array (e.g. "categories":[...]) inside prose. Keep
                    # scanning instead of returning the wrong shape.
                    if isinstance(parsed, list) and all(
                        isinstance(item, dict) for item in parsed
                    ):
                        return parsed
                    break
        # Unbalanced: try a salvage pass that truncates at the last complete object.
        salvaged = _salvage_objects(candidate[start:])
        if salvaged is not None:
            return salvaged
    # No array at all: the model may have answered in prose and stopped. Salvage
    # any complete {...} objects so one chatty response costs quality, not data.
    salvaged = _salvage_objects(text)
    if salvaged is not None:
        return salvaged
    return None


def _salvage_objects(chunk: str) -> list[Any] | None:
    """Recover complete `{...}` objects from a truncated array (max_tokens cuts)."""
    results: list[Any] = []
    depth = 0
    start = -1
    in_string = False
    escape = False
    for idx, ch in enumerate(chunk):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    results.append(json.loads(chunk[start : idx + 1]))
                except json.JSONDecodeError:
                    pass
                start = -1
    return results or None


def _chat_capable(entry: dict[str, Any]) -> bool:
    """True unless the catalog explicitly says the model cannot chat."""
    caps = entry.get("capabilities") or entry.get("modalities") or []
    if isinstance(caps, str):
        caps = [caps]
    if not caps:
        return True  # /v1/models omits capabilities: assume chat.
    lowered = {str(c).lower() for c in caps}
    return bool(lowered & {"chat", "chat/completions", "completions", "text-generation"})
