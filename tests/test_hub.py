"""Routing, streaming, Open-Jev handling, spending and logging."""

import asyncio
import json
import time

import httpx
import pytest
from conftest import CONFIG

from hub.config import load_settings
from hub.main import create_hub
from hub.router import OpenJev, simple_rule
from hub.store import BudgetExceeded, Store

EXTERNAL = "gpt-6-luna"
HARD = "Prove step by step that the square root of 2 is irrational."


def sent(call):
    return json.loads(call.content)


def wait_for_advice(world, index=-1):
    for _ in range(100):
        if world.log()[index]["jev_pii"] is not None:
            break
        time.sleep(0.05)
    return world.log()[index]


def test_key_is_required(world):
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic key-open"}):
        assert world.client.get("/v1/models", headers=headers).status_code == 401
        assert world.client.post("/v1/chat/completions", headers=headers, json={}).status_code == 401
    assert world.local_calls == []


def test_tiers_set_model_thinking_and_limit(world):
    for tier, model, thinking, limit in (("hub-document", "qwen3.5-4b", False, 1000),
                                         ("hub-reasoning", "qwen3.5-9b", True, 4000)):
        reply = world.chat(model=tier, max_tokens=99999)
        assert reply.status_code == 200
        assert reply.headers["x-hub-model"] == model
        body = sent(world.local_calls[-1])
        assert body["chat_template_kwargs"] == {"enable_thinking": thinking}
        assert body["max_tokens"] == limit


def test_tier_falls_back_to_another_loaded_local_model(world):
    world.loaded = {"qwen3.8-27b"}
    assert world.chat(model="hub-document").headers["x-hub-model"] == "qwen3.8-27b"


def test_unloaded_model_says_how_to_load_it(world):
    reply = world.chat(model="gemma-4-12b")
    assert reply.status_code == 503
    assert "hub-profile pair gemma-4-12b" in reply.json()["error"]["message"]


def test_shadow_mode_logs_but_does_not_follow_open_jev(world):
    world.jev_reasoning = 0.99
    assert world.chat("What is the capital of France?").headers["x-hub-tier"] == "hub-document"
    row = wait_for_advice(world)
    assert row["jev_reasoning"] == 0.99 and row["tier_reason"] == "simple_rule_shadow"


def test_shadow_mode_does_not_keep_anyone_waiting(make_world):
    config = {**CONFIG, "router": {**CONFIG["router"]}}
    world = make_world(config=config)
    world.hub.state.settings.router.auto_wait_seconds = 5
    world.jev_delay = 1.0
    started = time.monotonic()
    for _ in range(3):
        assert world.chat().status_code == 200
    assert time.monotonic() - started < 0.8
    assert len(world.jev_calls) == 1  # the others were skipped, not queued
    assert world.log()[0]["jev_pii"] is None
    assert wait_for_advice(world, 0)["jev_pii"] == 0.01
    assert [r["jev_pii"] for r in world.log()[1:]] == [None, None]


def test_shadow_mode_still_waits_when_advice_could_refuse_the_request(world):
    world.jev_pii = 0.97
    reply = world.chat(app="public-only")
    assert reply.status_code == 403 and world.local_calls == []


def test_active_mode_follows_open_jev(make_world):
    config = {**CONFIG, "router": {**CONFIG["router"], "mode": "active"}}
    world = make_world(config=config)
    world.jev_reasoning = 0.99
    assert world.chat("What is the capital of France?").headers["x-hub-tier"] == "hub-reasoning"
    world.jev_mode = "down"
    assert world.chat(HARD).headers["x-hub-tier"] == "hub-reasoning"
    assert world.log()[-1]["tier_reason"] == "simple_rule_no_advice"


def test_simple_rule():
    def ask(text):
        return simple_rule({"messages": [{"role": "user", "content": text}]})
    assert ask(HARD) == "hub-reasoning"
    assert ask("Summarize this paper in three bullets.") == "hub-document"


def test_model_list_shows_only_usable_models(world):
    def ids(app):
        reply = world.client.get("/v1/models", headers={"Authorization": f"Bearer key-{app}"})
        return [m["id"] for m in reply.json()["data"]]
    base = ["auto", "hub-document", "hub-reasoning", "qwen3.5-4b", "qwen3.5-9b"]
    assert ids("no-external") == base
    assert ids("open") == [*base, EXTERNAL]


def test_streaming(world):
    reply = world.chat(model="hub-document", stream=True)
    lines = [line[6:] for line in reply.text.split("\n\n") if line]
    assert lines[-1] == "[DONE]"
    chunks = [json.loads(line) for line in lines[:-1]]
    assert "".join(c["choices"][0]["delta"]["content"] for c in chunks) == "hello there"
    row = world.log()[-1]
    assert (row["prompt_tokens"], row["completion_tokens"], row["outcome"]) == (12, 3, "ok")
    with_usage = world.chat(model="hub-document", stream=True, stream_options={"include_usage": True})
    assert '"total_tokens": 15' in with_usage.text


def test_stream_that_breaks_is_reported(world, monkeypatch):
    def broken(request, usage=True):
        return httpx.Response(200, text='data: {"choices": [{"delta": {"content": "hel"}}]}\n\n')
    monkeypatch.setattr("conftest.chat_reply", broken)
    reply = world.chat(model="hub-document", stream=True)
    assert "stopped before finishing" in reply.text and "[DONE]" not in reply.text
    assert world.log()[-1]["outcome"] == "upstream_error"


def test_upstream_errors_hide_detail(world):
    world.local_status = 500
    reply = world.chat(model="hub-document")
    assert reply.status_code == 502 and "local failure" not in reply.text


@pytest.mark.parametrize("change", [
    {"messages": []}, {"messages": "hi"}, {"messages": [{"content": "x"}]}, {"n": 5}, {"stream": "yes"},
    {"max_tokens": -1}, {"max_tokens": True}, {"extra_body": {}},
    {"messages": [{"role": "user", "content": 5}]}, {"temperature": "a@example.edu"}, {"seed": [1]},
])
def test_bad_requests(world, change):
    assert world.chat(**change).status_code == 400
    assert world.local_calls == []


def test_broken_json(world):
    headers = {"Authorization": "Bearer key-open"}
    reply = world.client.post("/v1/chat/completions", headers=headers, content="{")
    assert reply.status_code == 400


def test_log_never_holds_text(world, tmp_path):
    marker = "zebra-marker"
    world.chat(marker, user=marker)
    world.chat(marker, model=marker)
    world.chat(marker, model=EXTERNAL, stream=True)
    world.chat(marker, data_class=marker)
    assert len(world.log()) == 4
    world.hub.state.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for file in tmp_path.glob("hub.db*"):
        assert marker.encode() not in file.read_bytes()


def test_external_cost_is_settled_from_usage(world):
    for stream in (False, True):
        assert world.chat(model=EXTERNAL, stream=stream).status_code == 200
        assert world.log()[-1]["cost_usd"] == pytest.approx((12 * 0.10 + 3 * 0.50) / 1e6)
    assert world.hub.state.store.spent_this_month() == pytest.approx(2 * 2.7e-6)
    assert sent(world.provider_calls[0])["max_completion_tokens"] == 4000


def test_cap_stops_before_sending(make_world):
    config = {**CONFIG, "external": {**CONFIG["external"], "monthly_cap_usd": 0.001}}
    world = make_world(config=config)
    reply = world.chat(model=EXTERNAL)
    assert reply.status_code == 429 and "$0.00" in reply.json()["error"]["message"]
    assert world.provider_calls == []


def test_unknown_cost_keeps_the_hold(world):
    store = world.hub.state.store
    world.provider_usage = False
    world.chat(model=EXTERNAL)
    held = store.spent_this_month()
    assert held > 0.002
    world.provider_status = 500
    world.chat(model=EXTERNAL)
    assert store.spent_this_month() > 1.9 * held
    before = store.spent_this_month()
    world.provider_status = 400
    assert world.chat(model=EXTERNAL).status_code == 400
    assert store.spent_this_month() == before


def test_provider_timeout_keeps_the_hold(world):
    world.provider_error = httpx.ReadTimeout("slow")
    assert world.chat(model=EXTERNAL).status_code == 502
    assert world.hub.state.store.spent_this_month() > 0.002


def test_refusals_by_the_proxy_itself_cost_nothing(make_world):
    world = make_world(proxy_enabled=False)
    assert world.chat(model=EXTERNAL).status_code == 502
    assert world.hub.state.store.spent_this_month() == 0


def test_requests_never_sent_cost_nothing(world):
    (world.tmp_path / "keys" / "openai" / "key").unlink()
    assert world.chat(model=EXTERNAL).status_code == 502
    assert world.provider_calls == []
    assert world.hub.state.store.spent_this_month() == 0


def test_reservations_cannot_overshoot(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.reserve("a", "m", 0.6, 1.0)
    with pytest.raises(BudgetExceeded):
        store.reserve("b", "m", 0.6, 1.0)
    store.settle("a", 0.1)
    store.reserve("b", "m", 0.6, 1.0)


def test_open_jev_gets_one_call_at_a_time_even_after_a_timeout():
    active = most = calls = 0

    async def slow(request):
        nonlocal active, most, calls
        calls += 1
        active += 1
        most = max(most, active)
        await asyncio.sleep(0.2)
        active -= 1
        return httpx.Response(200, json={"answers": {"pii": {"noul": 0.1}, "reasoning": {"noul": 0.2}}})

    async def run():
        settings = load_settings({}).router
        jev = OpenJev(settings, httpx.MockTransport(slow))
        body = {"messages": [{"role": "user", "content": "hi"}]}
        started = time.monotonic()
        # The first gives up early. The others must not reach the busy server.
        assert await asyncio.gather(*(jev.ask(body, 0.05) for _ in range(5))) == [None] * 5
        assert time.monotonic() - started < 0.18
        assert calls == 1
        assert (await jev.ask(body, 1)).reasoning == 0.2  # waits for the abandoned call, then works
        await jev.close()

    asyncio.run(run())
    assert most == 1


def test_missing_secrets_fail_at_startup(tmp_path):
    env = {"HUB_DB": str(tmp_path / "x.db"), "EXTERNAL_ENABLED": "true"}
    with pytest.raises(ValueError, match="VLLM_API_KEY"):
        create_hub(load_settings(env))
    with pytest.raises(ValueError, match="PROXY_TOKEN"):
        create_hub(load_settings(env | {"VLLM_API_KEY": "k"}))


def test_config_mistakes_fail_at_startup(tmp_path):
    import yaml
    for breakage in (
        lambda c: c["external"]["models"][EXTERNAL].pop("output_usd_per_million"),
        lambda c: c["external"]["models"][EXTERNAL].update(provider="nobody"),
        lambda c: c["tiers"]["hub-document"].update(models=["typo"]),
        lambda c: c["router"].update(mode="on"),
        lambda c: c.update(surprise=1),
    ):
        config = json.loads(json.dumps(CONFIG))
        breakage(config)
        (tmp_path / "c.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        with pytest.raises(ValueError):
            load_settings({"HUB_CONFIG": str(tmp_path / "c.yaml")})


def test_reasoning_prefers_gemma(world):
    world.loaded = {"qwen3.5-4b", "qwen3.5-9b", "gemma-4-12b"}
    assert world.chat(model="hub-reasoning").headers["x-hub-model"] == "gemma-4-12b"
