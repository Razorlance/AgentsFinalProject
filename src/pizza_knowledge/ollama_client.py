"""Small adapter for Ollama's local, non-streaming tool API."""

import json
from urllib.request import ProxyHandler, Request, build_opener


class Ollama:
    url = "http://127.0.0.1:11434"
    options = {"temperature": 0, "num_ctx": 8192, "num_predict": 480, "seed": 42}

    def __init__(self, model="qwen3:4b"):
        self.model = model
        self.opener = build_opener(ProxyHandler({}))

    def _request(self, path, timeout, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(self.url + path, data=data, headers={"Content-Type": "application/json"})
        with self.opener.open(req, timeout=timeout) as response:
            return json.load(response)

    def chat(self, messages, tools, timeout):
        return self._chat(messages, tools, timeout, self.options)

    def converse(self, messages, timeout):
        return self._chat(messages, [], timeout, {**self.options, "num_predict": 1800})

    def _chat(self, messages, tools, timeout, options):
        return self._request("/api/chat", timeout, {"model": self.model, "stream": False, "think": False,
                             "messages": messages, "tools": tools, "options": options, "keep_alive": "15m"})

    def metadata(self):
        version = self._request("/api/version", 5).get("version")
        tags = self._request("/api/tags", 5).get("models", [])
        row = next((m for m in tags if m.get("name") == self.model or m.get("name") == self.model + ":latest"), None)
        if row is None:
            raise ValueError(f"Model not installed: {self.model}; run ollama pull {self.model}")
        return {"model": self.model, "digest": row.get("digest"), "ollama_version": version,
                "details": row.get("details"), "options": self.options, "think": False}
