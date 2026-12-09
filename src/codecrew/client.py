"""Minimal OpenAI-compatible client for LM Studio (stdlib urllib only).

Key findings from probing the live server (borrowed from AutoDnD's client):
- glm-4.7-flash puts output in `reasoning_content` and returns empty `content` unless a
  system prompt instructs direct answers AND max_tokens is high enough (2000+) to finish.
- If content comes back empty, we raise ClientError rather than silently using reasoning text
  as the answer — that would be fabricating final output from internal reasoning.
"""
from __future__ import annotations

import json
import urllib.request
import urllib.error

DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"


class ClientError(RuntimeError):
    pass


def _post_json(url: str, payload: dict, timeout: float = 180.0) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise ClientError(f"HTTP {exc.code} from LM Studio: {body}") from exc
    except urllib.error.URLError as exc:
        raise ClientError(f"cannot reach LM Studio at {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        # socket timeout — never let it escape raw; the Flow handles ClientError honestly (retry/block)
        raise ClientError(f"timed out after {timeout}s waiting for LM Studio at {url}") from exc


def _get_json(url: str, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise ClientError(f"HTTP {exc.code} from LM Studio: {body}") from exc
    except urllib.error.URLError as exc:
        raise ClientError(f"cannot reach LM Studio at {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        # socket timeout — never let it escape raw; the Flow handles ClientError honestly (retry/block)
        raise ClientError(f"timed out after {timeout}s waiting for LM Studio at {url}") from exc


class LMStudioClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 180.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def list_models(self) -> list[str]:
        """Return the ids of models available on the server (connectivity check)."""
        data = _get_json(f"{self.base_url}/models", timeout=30.0)
        try:
            return [m["id"] for m in data["data"] if isinstance(m, dict) and m.get("id")]
        except (KeyError, TypeError) as exc:
            raise ClientError(f"unexpected LM Studio /models response shape: {str(data)[:500]}") from exc

    def chat(self, model: str, system: str, user: str, max_tokens: int = 2000) -> str:
        content, _tokens = self.chat_with_usage(model, system, user, max_tokens)
        return content

    def chat_with_usage(self, model: str, system: str, user: str, max_tokens: int = 2000) -> tuple[str, int]:
        """Chat call returning (content, total_tokens_used). Tokens feed the budget governor.

        Empty final content raises ClientError — never silently substitute reasoning text (AutoDnD lesson).
        """
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
        }
        data = _post_json(f"{self.base_url}/chat/completions", payload, self.timeout)
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ClientError(f"unexpected LM Studio response shape: {str(data)[:500]}") from exc
        content = (message.get("content") or "").strip()
        reasoning = (message.get("reasoning_content") or "").strip()
        finish = choice.get("finish_reason", "unknown")
        usage = data.get("usage") or {}
        tokens = int(usage.get("total_tokens") or (usage.get("completion_tokens", 0) + usage.get("prompt_tokens", 0)) or 0)
        if not content:
            raise ClientError(
                f"empty final content from {model} (finish={finish}, reasoning_len={len(reasoning)}). "
                "Do NOT treat reasoning text as the answer — record a parse_error instead."
            )
        return content, tokens
