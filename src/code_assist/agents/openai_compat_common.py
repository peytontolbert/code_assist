from __future__ import annotations

import json
from typing import Any


def extract_first_json_object(text: str) -> dict[str, Any]:
    """
    Extract the first JSON object from a string (best-effort).

    This is more robust than naive {..} regexes because it uses the JSON decoder
    to find the first complete object starting at the first '{'.
    """
    s = (text or "").strip()
    if not s:
        raise ValueError("Model response was empty")

    # Fast path: exact JSON object.
    if s.startswith("{") and s.endswith("}"):
        obj = json.loads(s)
        if not isinstance(obj, dict):
            raise ValueError("Expected a JSON object")
        return obj

    start = s.find("{")
    if start < 0:
        raise ValueError("Model response did not contain a JSON object")

    dec = json.JSONDecoder()
    try:
        obj, _end = dec.raw_decode(s[start:])
    except json.JSONDecodeError as e:
        raise ValueError("Model response did not contain a valid JSON object") from e
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


def extract_chat_completions_content(resp: Any) -> str:
    """
    Extract assistant content from an OpenAI-compatible Chat Completions response.

    Handles common error shapes (e.g. {"error": {...}}) and provides clearer
    exceptions than KeyError/IndexError when the response is unexpected.
    """
    if not isinstance(resp, dict):
        raise ValueError("Unexpected response type from model provider")

    # OpenAI-style error payload.
    err = resp.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "Unknown error")
        typ = err.get("type")
        code = err.get("code")
        extra = []
        if typ:
            extra.append(f"type={typ}")
        if code:
            extra.append(f"code={code}")
        suffix = f" ({', '.join(extra)})" if extra else ""
        raise RuntimeError(f"Model provider error: {msg}{suffix}")

    choices = resp.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Model provider response missing non-empty 'choices'")

    c0 = choices[0]
    if not isinstance(c0, dict):
        raise ValueError("Model provider response has invalid 'choices[0]'")

    # Standard chat completions shape.
    msg = c0.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content

    # Some compatible providers may return a legacy `text` field.
    txt = c0.get("text")
    if isinstance(txt, str):
        return txt

    raise ValueError("Model provider response missing message content")


