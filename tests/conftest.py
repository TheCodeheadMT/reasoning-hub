"""Fakes for every upstream, wired through the real hub and the real external proxy."""

import asyncio
import copy
import hashlib
import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from hub.config import load_settings
from hub.external_proxy import create_proxy
from hub.main import create_hub

CONFIG = yaml.safe_load((Path(__file__).parent.parent / "config" / "hub.yaml").read_text(encoding="utf-8"))
VLLM_KEY = "vllm-test-key"
PROXY_TOKEN = "proxy-test-token"
PROVIDER_KEY = "provider-test-key"


def chat_reply(request: httpx.Request, usage=True) -> httpx.Response:
    body = json.loads(request.content)
    counts = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
    if not body.get("stream"):
        reply = {"id": "x", "object": "chat.completion", "model": body["model"],
                 "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello there"}}]}
        return httpx.Response(200, json=reply | ({"usage": counts} if usage else {}))
    chunks = [{"choices": [{"index": 0, "delta": {"content": word}}]} for word in ("hello ", "there")]
    if usage:
        chunks.append({"choices": [], "usage": counts})
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


class World:
    """One hub, one proxy and recorded fake upstreams."""

    def __init__(self, tmp_path, config=None, external_enabled=True, proxy_enabled=True):
        self.tmp_path = tmp_path
        self.loaded = {"qwen3.5-4b", "qwen3.5-9b"}
        self.local_calls, self.provider_calls, self.jev_calls = [], [], []
        self.jev_pii, self.jev_reasoning = 0.01, 0.1
        self.jev_mode, self.jev_delay = "ok", 0.0
        self.provider_status, self.provider_usage, self.provider_error = 200, True, None
        self.local_status = 200
        self.config = copy.deepcopy(config or CONFIG)
        self.config["router"].update(auto_wait_seconds=0.15, external_wait_seconds=0.3)

        (tmp_path / "hub.yaml").write_text(yaml.safe_dump(self.config), encoding="utf-8")
        apps = [
            self._app("open", "public", ["public", "internal", "pii", "cui"], True),
            self._app("no-external", "public", ["public", "internal", "pii", "cui"], False),
            self._app("restricted", "pii", ["public", "internal", "pii", "cui"], True),
            self._app("public-only", "public", ["public"], True),
        ]
        (tmp_path / "apps.yaml").write_text(yaml.safe_dump({"apps": apps}), encoding="utf-8")
        keys = tmp_path / "keys" / "openai"
        keys.mkdir(parents=True, exist_ok=True)
        (keys / "key").write_text(PROVIDER_KEY + "\n", encoding="utf-8")

        def settings(enabled):
            return load_settings({
                "HUB_CONFIG": str(tmp_path / "hub.yaml"), "HUB_APPS": str(tmp_path / "apps.yaml"),
                "HUB_DB": str(tmp_path / "hub.db"), "VLLM_API_KEY": VLLM_KEY, "PROXY_TOKEN": PROXY_TOKEN,
                "PROVIDER_KEYS_DIR": str(tmp_path / "keys"), "EXTERNAL_ENABLED": "true" if enabled else "false",
            })

        self.proxy = create_proxy(settings(proxy_enabled), httpx.MockTransport(self._provider))
        self.hub = create_hub(
            settings(external_enabled),
            local_transport=httpx.MockTransport(self._local),
            jev_transport=httpx.MockTransport(self._jev),
            proxy_transport=httpx.ASGITransport(app=self.proxy),
        )
        self.client = TestClient(self.hub)

    @staticmethod
    def _app(name, default, allowed, external):
        return {"name": name, "key_sha256": hashlib.sha256(f"key-{name}".encode()).hexdigest(),
                "default_class": default, "allowed_classes": allowed, "external": external}

    async def _local(self, request):
        host = request.url.host
        model = next(m for m, d in self.config["local_models"].items() if httpx.URL(d["base_url"]).host == host)
        if model not in self.loaded:
            raise httpx.ConnectError("refused")
        assert request.headers["authorization"] == f"Bearer {VLLM_KEY}"
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": model}]})
        self.local_calls.append(request)
        if self.local_status != 200:
            return httpx.Response(self.local_status, json={"error": {"message": "local failure"}})
        return chat_reply(request)

    async def _provider(self, request):
        self.provider_calls.append(request)
        if self.provider_error:
            raise self.provider_error
        if self.provider_status != 200:
            return httpx.Response(self.provider_status, json={"error": {"message": "provider detail"}})
        return chat_reply(request, self.provider_usage)

    async def _jev(self, request):
        self.jev_calls.append(json.loads(request.content))
        await asyncio.sleep(self.jev_delay)
        if self.jev_mode == "down":
            raise httpx.ConnectError("refused")
        if self.jev_mode == "error":
            return httpx.Response(500, json={"error": "model inference failed"})
        if self.jev_mode == "too_long":
            return httpx.Response(422, json={"error": "Input length exceeds max_length"})
        if self.jev_mode == "garbage":
            return httpx.Response(200, json={"answers": {"pii": {"noul": "low"}, "reasoning": {"noul": 7}}})
        return httpx.Response(200, json={"answers": {
            "pii": {"type": "noul", "noul": self.jev_pii},
            "reasoning": {"type": "noul", "noul": self.jev_reasoning}}})

    def chat(self, content="Why is the sky blue?", model="auto", app="open", data_class=None, **extra):
        headers = {"Authorization": f"Bearer key-{app}"}
        if data_class is not None:
            headers["X-Data-Class"] = data_class
        messages = extra.pop("messages", [{"role": "user", "content": content}])
        return self.client.post("/v1/chat/completions", headers=headers,
                                json={"model": model, "messages": messages, **extra})

    def log(self):
        return self.hub.state.store.requests()


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    with made.client:
        yield made


@pytest.fixture
def make_world(tmp_path):
    made = []

    def build(**kwargs):
        folder = tmp_path / f"w{len(made)}"
        folder.mkdir()
        world = World(folder, **kwargs)
        world.client.__enter__()
        made.append(world)
        return world

    yield build
    for world in made:
        world.client.__exit__(None, None, None)
