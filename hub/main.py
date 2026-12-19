"""The hub: one chat API in front of local and external models."""

import hashlib
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import App, Settings, load_settings
from .dataclass_rules import DataClass, PolicyError, classify, require_external_allowed
from .request import BadRequest, output_limit, read_json, upstream_body, validate
from .router import OpenJev, simple_rule
from .store import BudgetExceeded, Store, utc_now

log = logging.getLogger("hub")
PROBE_SECONDS = 5.0


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Target:
    model: str
    supplier: str  # "local" or "external"
    body: dict
    worst_usd: float = 0.0


class Hub:
    def __init__(self, settings: Settings, local_transport=None, jev_transport=None, proxy_transport=None):
        self.settings = settings
        self.store = Store(settings.db_path)
        self.jev = OpenJev(settings.router, jev_transport)
        timeout = httpx.Timeout(300, connect=5)
        self.local = httpx.AsyncClient(transport=local_transport, timeout=timeout)
        self.proxy = httpx.AsyncClient(transport=proxy_transport, timeout=timeout)
        self._probes: dict[str, tuple[float, bool]] = {}

    async def close(self):
        await self.jev.close()
        await self.local.aclose()
        await self.proxy.aclose()
        self.store.close()

    def app_for(self, request: Request) -> App:
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        digest = hashlib.sha256(key.strip().encode()).hexdigest()
        found = None
        for app in self.settings.apps:
            if hmac.compare_digest(app.key_sha256, digest):
                found = app
        if found is None or scheme.lower() != "bearer":
            raise Refused(401, "missing or unknown app key")
        return found

    def external_open(self, app: App) -> bool:
        return self.settings.external.enabled and app.external

    async def is_loaded(self, name: str) -> bool:
        checked, loaded = self._probes.get(name, (-PROBE_SECONDS, False))
        if time.monotonic() - checked < PROBE_SECONDS:
            return loaded
        try:
            reply = await self.local.get(self.settings.local_models[name].base_url + "/models",
                                         headers=self._local_headers(), timeout=2)
            loaded = reply.status_code == 200 and name in [m["id"] for m in reply.json()["data"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as problem:
            loaded = False
            # A refused connection is normal for a model that is scaled to zero.
            if not isinstance(problem, httpx.ConnectError):
                log.warning("check of %s failed: %s", name, type(problem).__name__)
        self._probes[name] = (time.monotonic(), loaded)
        return loaded

    def _local_headers(self):
        return {"Authorization": f"Bearer {self.settings.vllm_api_key}"}

    async def decide(self, app: App, body: dict, declared: DataClass, row: dict) -> Target:
        """Apply the request rules in order and fill in the log row as each is decided."""
        settings, name = self.settings, body["model"]
        data_class, reason = classify(declared, body)
        row.update(data_class=data_class.label, class_reason=reason)
        if data_class not in app.allowed_classes:
            raise Refused(403, f"this app may not send {data_class.label} data ({reason})")

        external = settings.external.models.get(name)
        if external and not self.external_open(app):
            raise Refused(403, "external models are not enabled for this app")
        if external and data_class is not DataClass.PUBLIC:
            raise Refused(403, f"{data_class.label} data may not go to an external model ({reason})")

        advice = None
        router = settings.router
        # In shadow mode, wait for advice only when it could change what happens to the request.
        could_refuse = data_class < DataClass.PII and DataClass.PII not in app.allowed_classes
        if name == "auto" and router.mode == "shadow" and not could_refuse:
            row["reasoning_threshold"] = router.reasoning_threshold

            def report(late):
                row.update(jev_pii=late.pii, jev_reasoning=late.reasoning)
                self.store.add_advice(row["id"], late.pii, late.reasoning)

            self.jev.ask_later(body, report)
        elif external or name == "auto":
            wait = router.external_wait_seconds if external else router.auto_wait_seconds
            advice = await self.jev.ask(body, wait)
            row["reasoning_threshold"] = router.reasoning_threshold
            if advice:
                row.update(jev_pii=advice.pii, jev_reasoning=advice.reasoning)
                if advice.pii >= router.pii_threshold and data_class < DataClass.PII:
                    data_class = DataClass.PII
                    row.update(data_class=data_class.label, class_reason="open_jev")
                    if data_class not in app.allowed_classes:
                        raise Refused(403, "this app may not send pii data (open_jev)")

        if external:
            if advice is None:
                raise Refused(503, "the personal-information check is unavailable; external models need it")
            if advice.trimmed:
                raise Refused(403, "the request is too long to check fully, so it may not go to an external model")
            if data_class is not DataClass.PUBLIC:
                raise Refused(403, f"{data_class.label} data may not go to an external model (open_jev)")
            return self._external_target(name, body)
        return await self._local_target(name, body, advice, row)

    def _external_target(self, name: str, body: dict) -> Target:
        external = self.settings.external
        model = external.models[name]
        limit = output_limit(body, external.max_output_tokens)
        sent = upstream_body(body, name, external.providers[model.provider].max_tokens_field, limit)
        # A token is at least one byte, so the body size is a safe upper bound on input tokens.
        most_input = len(json.dumps(sent, ensure_ascii=False).encode()) + 1000
        worst = (most_input * model.input_usd_per_million + limit * model.output_usd_per_million) / 1e6
        return Target(name, "external", sent, worst)

    async def _local_target(self, name: str, body: dict, advice, row: dict) -> Target:
        settings = self.settings
        if name == "auto":
            rule = simple_rule(body)
            if advice and settings.router.mode == "active":
                over = advice.reasoning >= settings.router.reasoning_threshold
                tier_name, why = ("hub-reasoning" if over else "hub-document"), "open_jev"
            else:
                shadow = settings.router.mode == "shadow"
                tier_name, why = rule, ("simple_rule_shadow" if shadow else "simple_rule_no_advice")
        elif name in settings.tiers:
            tier_name, why = name, "named"
        elif name in settings.local_models:
            row.update(tier_reason="named_model")
            if not await self.is_loaded(name):
                hint = settings.local_models[name].load_hint
                raise Refused(503, f"{name} is not loaded. Load it with: {hint}")
            limit = output_limit(body, settings.local_models[name].max_output_tokens)
            return Target(name, "local", upstream_body(body, name, "max_tokens", limit))
        else:
            raise Refused(404, f"unknown model {name}")

        row.update(tier=tier_name, tier_reason=why)
        tier = settings.tiers[tier_name]
        for model in tier.models:
            if await self.is_loaded(model):
                sent = upstream_body(body, model, "max_tokens", output_limit(body, tier.max_tokens))
                sent["chat_template_kwargs"] = {"enable_thinking": tier.thinking}
                return Target(model, "local", sent)
        raise Refused(503, "no local model is loaded for this tier")

    async def open(self, target: Target, data_class: DataClass, app: App, request_id: str) -> httpx.Response:
        """Send the request. For external targets the data rule is checked again right here."""
        if target.supplier == "local":
            url = self.settings.local_models[target.model].base_url + "/chat/completions"
            request = self.local.build_request("POST", url, headers=self._local_headers(), json=target.body)
            return await self.local.send(request, stream=True)
        if not self.external_open(app):
            raise PolicyError("external models are not enabled for this app")
        require_external_allowed(data_class, target.body)
        self.store.reserve(request_id, target.model, target.worst_usd, self.settings.external.monthly_cap_usd)
        headers = {"Authorization": f"Bearer {self.settings.proxy_token}", "X-Hub-Data-Class": data_class.label}
        request = self.proxy.build_request("POST", self.settings.external.proxy_url + "/chat/completions",
                                           headers=headers, json=target.body)
        return await self.proxy.send(request, stream=True)

    def settle(self, request_id: str, target: Target, usage: dict | None, row: dict):
        """Record tokens and cost. With no usage report, the worst-case hold stays."""
        prompt, completion = (usage or {}).get("prompt_tokens"), (usage or {}).get("completion_tokens")
        row.update(prompt_tokens=prompt, completion_tokens=completion)
        if target.supplier == "local":
            row["cost_usd"] = 0.0
        elif isinstance(prompt, int) and isinstance(completion, int):
            price = self.settings.external.models[target.model]
            row["cost_usd"] = (prompt * price.input_usd_per_million
                               + completion * price.output_usd_per_million) / 1e6
            self.store.settle(request_id, row["cost_usd"])
        else:
            row["cost_usd"] = target.worst_usd


def error(status: int, message: str, headers=None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "hub_error"}}, status, headers)


def create_hub(settings: Settings, **transports) -> FastAPI:
    if not settings.vllm_api_key:
        raise ValueError("VLLM_API_KEY is required")
    if settings.external.enabled and not settings.proxy_token:
        raise ValueError("PROXY_TOKEN is required when external models are enabled")
    hub = Hub(settings, **transports)

    @asynccontextmanager
    async def lifespan(_):
        yield
        await hub.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state = hub

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/v1/models")
    async def models(request: Request):
        try:
            caller = hub.app_for(request)
        except Refused as refused:
            return error(refused.status, str(refused))
        async with anyio.create_task_group() as group:
            for name in settings.local_models:
                group.start_soon(hub.is_loaded, name)
        loaded = [name for name in settings.local_models if await hub.is_loaded(name)]
        tiers = [name for name, tier in settings.tiers.items() if set(tier.models) & set(loaded)]
        entries = [(name, "local") for name in (["auto"] if tiers else []) + tiers + loaded]
        if hub.external_open(caller):
            entries += [(name, "external") for name in settings.external.models]
        return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": o} for n, o in entries]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        started, request_id = time.monotonic(), uuid.uuid4().hex
        row = {"id": request_id, "created_at": utc_now().isoformat(timespec="milliseconds")}
        headers = {"X-Hub-Request-Id": request_id}

        def finish(status: int, outcome: str):
            row.update(status=status, outcome=outcome, total_ms=round((time.monotonic() - started) * 1000))
            hub.store.record(**row)

        def refuse(status: int, message: str, outcome: str):
            finish(status, outcome)
            return error(status, message, headers)

        try:
            caller = hub.app_for(request)
        except Refused as refused:
            return refuse(refused.status, str(refused), "refused")
        row["app"] = caller.name
        try:
            body = await read_json(request)
            validate(body)
            given = request.headers.get("x-data-class")
            declared = caller.default_class if given is None else DataClass.parse(given)
            known = (body["model"] in settings.local_models or body["model"] in settings.external.models
                     or body["model"] in settings.tiers or body["model"] == "auto")
            # A caller could put anything in an unknown name, so it is not logged.
            row.update(declared_class=declared.label, requested_model=body["model"] if known else "unknown",
                       stream=int(body.get("stream", False)))
            if declared not in caller.allowed_classes:
                raise Refused(403, f"this app may not send {declared.label} data")
            target = await hub.decide(caller, body, declared, row)
            row.update(model=target.model, supplier=target.supplier)
            data_class = DataClass.parse(row["data_class"])
            upstream = await hub.open(target, data_class, caller, request_id)
        except BadRequest as problem:
            return refuse(problem.status, str(problem), "bad_request")
        except ValueError as problem:
            return refuse(400, str(problem), "bad_request")
        except Refused as refused:
            return refuse(refused.status, str(refused), "refused")
        except PolicyError as problem:
            return refuse(403, str(problem), "refused")
        except BudgetExceeded as problem:
            return refuse(429, str(problem), "budget")
        except httpx.HTTPError:
            # For an external target the hold stays: the request may have been billed.
            hub._probes.pop(target.model, None)
            return refuse(503, f"{target.model} did not answer", "upstream_unreachable")

        headers.update({"X-Hub-Model": target.model, "X-Hub-Data-Class": row["data_class"],
                        "X-Hub-Tier": row.get("tier") or "none"})
        if upstream.status_code != 200:
            await upstream.aclose()
            status = upstream.status_code
            never_sent = upstream.headers.get("x-proxy-sent") == "no"
            if target.supplier == "external" and (never_sent or 400 <= status < 500):
                hub.store.settle(request_id, 0.0)  # no tokens were produced
            # Upstream errors can quote the prompt, so only the status is passed on.
            shown = status if status in (400, 413, 422, 429) else 502
            return refuse(shown, f"{target.model} returned status {status}", "upstream_error")

        if not body.get("stream"):
            try:
                payload = json.loads(await upstream.aread())
            except (httpx.HTTPError, ValueError):
                hub.settle(request_id, target, None, row)
                return refuse(502, f"{target.model} sent an incomplete reply", "upstream_error")
            finally:
                await upstream.aclose()
            hub.settle(request_id, target, payload.get("usage"), row)
            finish(200, "ok")
            return JSONResponse(payload, headers=headers)

        wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        async def relay():
            usage, outcome = None, "client_left"
            try:
                async for line in upstream.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        outcome = "ok"
                        yield "data: [DONE]\n\n"
                        break
                    chunk = json.loads(data)
                    usage = chunk.get("usage") or usage
                    if chunk.get("choices"):
                        row.setdefault("first_token_ms", round((time.monotonic() - started) * 1000))
                    elif not wants_usage:
                        continue
                    yield f"data: {data}\n\n"
                else:
                    raise ValueError("stream ended early")
            except (httpx.HTTPError, ValueError):
                outcome = "upstream_error"
                message = {"error": {"message": f"{target.model} stopped before finishing", "type": "hub_error"}}
                yield f"data: {json.dumps(message)}\n\n"
            finally:
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()
                hub.settle(request_id, target, usage, row)
                finish(200, outcome)

        return StreamingResponse(relay(), media_type="text/event-stream", headers=headers)

    return app


def app() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    return create_hub(load_settings())
