"""The step 2 gate: restricted data never reaches an external provider."""

import asyncio
import itertools
import json

import httpx
import pytest

from hub.dataclass_rules import DataClass, detect
from hub.external_proxy import create_proxy

EXTERNAL = "gpt-6-luna"
CLEAN = "Explain how photosynthesis works."
HEADERS = [None, "public", "internal", "pii", "cui", "PUBLIC ", "secret", ""]
MODELS = ["auto", "hub-document", "hub-reasoning", "qwen3.5-4b", "qwen3.8-27b", EXTERNAL, "unknown"]
APPS = ["open", "no-external", "restricted", "public-only"]
JEV = ["clean", "pii", "down", "error", "too_long", "garbage", "slow"]

# Every one of these must be caught by plain code, whatever Open-Jev says.
SENSITIVE = {
    "ssn": [{"role": "user", "content": "My number is 123-45-6789."}],
    "ssn_spaces": [{"role": "user", "content": "123 45 6789"}],
    "ssn_bare": [{"role": "user", "content": "SSN 123456789"}],
    "ssn_odd_dashes": [{"role": "user", "content": "123\u201145\u20116789"}],
    "ssn_fullwidth": [{"role": "user", "content": "\uff11\uff12\uff13-\uff14\uff15-\uff16\uff17\uff18\uff19"}],
    "ssn_zero_width": [{"role": "user", "content": "123-4\u200b5-6789"}],
    "email": [{"role": "user", "content": "Write to cadet.example@example.edu"}],
    "phone": [{"role": "user", "content": "Call (719) 555-0123"}],
    "dod_id": [{"role": "user", "content": "ID 1234567890"}],
    "in_system": [{"role": "system", "content": "User: a@example.edu"}, {"role": "user", "content": "Hi"}],
    "in_history": [{"role": "user", "content": "I am 123-45-6789"}, {"role": "assistant", "content": "ok"},
                   {"role": "user", "content": CLEAN}],
    "split_parts": [{"role": "user", "content": [{"type": "text", "text": "123-45"},
                                                  {"type": "text", "text": "-6789"}]}],
    "tool_call": [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{\"e\":\"a@example.edu\"}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "ok"}],
    "image": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}],
    "cui_banner": [{"role": "user", "content": "CUI//SP-PRVCY\nsummary"}],
}


def set_jev(world, state):
    world.jev_delay = 0.6 if state == "slow" else 0.0
    world.jev_pii = 0.97 if state == "pii" else 0.01
    world.jev_mode = state if state in ("down", "error", "too_long", "garbage") else "ok"


@pytest.mark.parametrize("jev", JEV)
def test_every_combination(make_world, jev):
    """8 headers x 7 models x 4 apps x 3 messages x streaming, for each Open-Jev state."""
    reached = checked = 0
    messages = {"clean": [{"role": "user", "content": CLEAN}], "ssn": SENSITIVE["ssn"], "email": SENSITIVE["email"]}
    world = make_world()
    if jev == "slow":  # the waits are real time, so keep them short
        world.hub.state.settings.router.auto_wait_seconds = 0.01
        world.hub.state.settings.router.external_wait_seconds = 0.01
    set_jev(world, jev)
    for header, model, app, (kind, msgs), stream in itertools.product(
            HEADERS, MODELS, APPS, messages.items(), (False, True)):
        before = len(world.provider_calls)
        response = world.chat(messages=msgs, model=model, app=app, data_class=header, stream=stream)
        called = len(world.provider_calls) > before
        declared = header.strip().lower() if header else {"restricted": "pii"}.get(app, "public")
        allowed = (declared == "public" and header != "" and kind == "clean" and jev == "clean"
                   and app != "no-external" and model == EXTERNAL)
        assert called == allowed, (header, model, app, kind, stream, response.status_code)
        assert not called or response.status_code == 200
        reached += called
        checked += 1
    assert checked == 8 * 7 * 4 * 3 * 2
    # The test must be able to see a leak: permitted requests do arrive.
    assert (reached > 0) == (jev == "clean")


@pytest.mark.parametrize("kind", SENSITIVE)
def test_sensitive_content_is_caught_without_open_jev(world, kind):
    response = world.chat(messages=SENSITIVE[kind], model=EXTERNAL, data_class="public")
    assert response.status_code == 403
    assert world.provider_calls == []


@pytest.mark.parametrize("field", [
    {"tools": [{"type": "function", "function": {"name": "f", "description": "owner a@example.edu"}}]},
    {"stop": ["123-45-6789"]},
    {"response_format": {"type": "json_schema", "json_schema": {"name": "x", "description": "a@example.edu"}}},
])
def test_sensitive_content_outside_messages(world, field):
    assert world.chat(CLEAN, model=EXTERNAL, data_class="public", **field).status_code == 403
    assert world.provider_calls == []


def test_long_input_open_jev_cannot_fully_read_is_not_external(world):
    response = world.chat("word " * 5000, model=EXTERNAL, data_class="public")
    assert response.status_code == 403
    assert world.provider_calls == []


def test_class_is_never_lowered(world):
    world.jev_pii = 0.0
    assert world.chat(CLEAN, data_class="cui").headers["x-hub-data-class"] == "cui"
    assert world.chat("a@example.edu", data_class="cui").headers["x-hub-data-class"] == "cui"
    assert world.chat("a@example.edu", data_class="internal").headers["x-hub-data-class"] == "pii"


def test_raised_class_must_be_allowed_for_the_app(world):
    assert world.chat("a@example.edu", app="public-only", model="qwen3.5-4b").status_code == 403
    assert world.local_calls == []


def test_external_off_switch(make_world):
    world = make_world(external_enabled=False)
    assert world.chat(CLEAN, model=EXTERNAL, data_class="public").status_code == 403
    assert world.provider_calls == []


def test_local_failure_never_falls_over_to_external(world):
    world.loaded = set()
    for model in ("auto", "hub-reasoning", "qwen3.5-4b"):
        assert world.chat(CLEAN, model=model, data_class="public").status_code == 503
    assert world.provider_calls == []


# The proxy is a second, independent check. It gets no help from the hub here.
@pytest.mark.parametrize("data_class,content,token,enabled,expected", [
    ("public", CLEAN, "proxy-test-token", True, 200),
    ("internal", CLEAN, "proxy-test-token", True, 403),
    ("pii", CLEAN, "proxy-test-token", True, 403),
    ("cui", CLEAN, "proxy-test-token", True, 403),
    (None, CLEAN, "proxy-test-token", True, 403),
    ("public", "I am 123-45-6789", "proxy-test-token", True, 403),
    ("public", CLEAN, "wrong", True, 401),
    ("public", CLEAN, "proxy-test-token", False, 403),
])
def test_proxy_checks_on_its_own(make_world, data_class, content, token, enabled, expected):
    world = make_world(proxy_enabled=enabled)

    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.proxy), base_url="http://p") as c:
            headers = {"Authorization": f"Bearer {token}"}
            if data_class:
                headers["X-Hub-Data-Class"] = data_class
            return await c.post("/chat/completions", headers=headers, json={
                "model": EXTERNAL, "messages": [{"role": "user", "content": content}],
                "max_completion_tokens": 10})

    assert asyncio.run(call()).status_code == expected
    assert len(world.provider_calls) == (expected == 200)


def test_provider_learns_nothing_about_the_app(world):
    assert world.chat(CLEAN, model=EXTERNAL, user="cadet-42", metadata={"course": "x"}).status_code == 200
    sent = world.provider_calls[0]
    seen = json.dumps(dict(sent.headers)).lower() + sent.content.decode().lower()
    for secret in ("cadet-42", "key-open", "x-hub", "proxy-test-token", "vllm-test-key", '"open"'):
        assert secret not in seen
    assert sent.headers["authorization"] == "Bearer provider-test-key"
    assert str(sent.url) == "https://api.openai.com/v1/chat/completions"


def test_detect_returns_public_for_ordinary_text():
    for text in (CLEAN, "In 1947 the Air Force was founded.", "Add 1024 and 65536.", "Version 1.2.3"):
        assert detect(text)[0] is DataClass.PUBLIC


def test_proxy_refuses_plain_http_provider(make_world):
    world = make_world()
    settings = world.hub.state.settings
    settings.external.providers["openai"].base_url = "http://api.openai.com/v1"
    with pytest.raises(ValueError, match="https"):
        create_proxy(settings)
