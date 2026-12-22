"""Optional OpenAI-compatible LLM transport for research-only workflows.

No trading or execution methods live here. Credentials are read from the process
environment and are never persisted or included in diagnostics.
"""
from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class AIModelError(RuntimeError):
    """Model configuration, transport, or response error."""


def _configuration(environ=None):
    env = os.environ if environ is None else environ
    api_key = env.get("BEAST_AI_API_KEY", "").strip()
    model = env.get("BEAST_AI_MODEL", "").strip()
    base_url = (env.get("BEAST_AI_BASE_URL", "").strip() or "https://api.openai.com/v1").rstrip("/")
    if not api_key:
        raise AIModelError("BEAST_AI_API_KEY is not configured")
    if not model:
        raise AIModelError("BEAST_AI_MODEL is not configured")
    if not base_url.startswith("https://"):
        raise AIModelError("BEAST_AI_BASE_URL must use HTTPS")
    return api_key, model, base_url


def request_chat(messages, *, json_mode=False, timeout=45, environ=None):
    """Call a configured OpenAI-compatible chat-completions endpoint."""
    if not isinstance(messages, list) or not messages:
        raise AIModelError("At least one chat message is required")
    if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 120:
        raise AIModelError("timeout must be between 1 and 120 seconds")
    api_key, model, base_url = _configuration(environ)
    payload = {"model": model, "messages": messages, "temperature": 0.1}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    request = Request(
        base_url + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key,
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        # Do not echo request headers, URL query strings, or credential values.
        raise AIModelError(f"AI provider request failed: {type(exc).__name__}") from exc
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIModelError("AI provider returned an invalid chat response") from exc
    if not isinstance(content, str) or not content.strip():
        raise AIModelError("AI provider returned empty content")
    return content.strip()


def request_json(messages, *, timeout=45, environ=None):
    """Request and parse a JSON object from the configured model."""
    content = request_chat(messages, json_mode=True, timeout=timeout, environ=environ)
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise AIModelError("AI provider did not return valid JSON") from exc
    if not isinstance(result, dict):
        raise AIModelError("AI provider JSON response must be an object")
    return result
