"""Ollama OpenAI-compatible adapter.

Qwen 3.8 keeps thinking context across turns when ``preserve_thinking`` is set.
Other Ollama models are forwarded unchanged.
"""

from __future__ import annotations

import json

from wai.proxy.providers.base import PassthroughAdapter
from wai.proxy.registry import Model


class OllamaAdapter(PassthroughAdapter):
    def transform_request(self, body: bytes, model: Model) -> bytes:
        if "qwen3.8" not in (model.name or ""):
            return body
        try:
            doc = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return body
        if not isinstance(doc, dict) or "messages" not in doc:
            return body
        if "preserve_thinking" not in doc:
            doc["preserve_thinking"] = True
        return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
