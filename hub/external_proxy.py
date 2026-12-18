"""The only process with provider keys and internet access. It repeats the data rule on its own."""

import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Settings, load_settings
from .dataclass_rules import DataClass, PolicyError, require_external_allowed
from .request import BadRequest, read_json, upstream_body, validate

log = logging.getLogger("hub.external_proxy")


def error(status: int, message: str, sent: bool = False) -> JSONResponse:
    # Lets the hub release its spending hold when nothing reached the provider.
    return JSONResponse({"error": {"message": message}}, status, {"X-Proxy-Sent": "yes" if sent else "no"})


def create_proxy(settings: Settings, transport=None) -> FastAPI:
    external = settings.external
    for name, provider in external.providers.items():
        if not provider.base_url.startswith("https://"):
            raise ValueError(f"provider {name} must use https")
    if not settings.proxy_token:
        raise ValueError("PROXY_TOKEN is required")
    client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(300, connect=10), follow_redirects=False)

    @asynccontextmanager
    async def lifespan(_):
        yield
        await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.post("/chat/completions")
    async def chat(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(token.encode(), settings.proxy_token.encode()):
            return error(401, "bad proxy token")
        if not external.enabled:
            return error(403, "external models are turned off")
        try:
            body = await read_json(request)
            validate(body)
            data_class = DataClass.parse(request.headers.get("x-hub-data-class", "missing"))
            require_external_allowed(data_class, body)
        except BadRequest as problem:
            return error(problem.status, str(problem))
        except (ValueError, PolicyError) as problem:
            log.warning("refused a request: %s", type(problem).__name__)
            return error(403, "only public data may go to an external model")

        model = external.models.get(body["model"])
        if model is None:
            return error(404, "model is not on the external list")
        provider = external.providers[model.provider]
        limit = body.get(provider.max_tokens_field)
        if limit is None or limit > external.max_output_tokens:
            return error(400, f"{provider.max_tokens_field} is missing or above the limit")
        try:
            key = (Path(settings.provider_keys_dir) / model.provider / "key").read_text(encoding="utf-8").strip()
        except OSError:
            key = ""
        if not key:
            return error(503, f"no API key is installed for {model.provider}")

        # Headers are built from nothing, so none of the hub's headers can leak through.
        outgoing = client.build_request("POST", provider.base_url.rstrip("/") + "/chat/completions",
                                        headers={"Authorization": f"Bearer {key}"},
                                        json=upstream_body(body, body["model"], provider.max_tokens_field, limit))
        try:
            reply = await client.send(outgoing, stream=True)
        except httpx.ConnectError:
            return error(502, "could not connect to the provider")
        except httpx.HTTPError:
            return error(504, "the provider did not answer", sent=True)
        log.info("provider=%s model=%s class=%s status=%s", model.provider, body["model"], data_class.label,
                 reply.status_code)

        async def relay():
            try:
                async for chunk in reply.aiter_bytes():
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await reply.aclose()

        return StreamingResponse(relay(), reply.status_code,
                                 media_type=reply.headers.get("content-type", "application/json"))

    return app


def app() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    return create_proxy(load_settings())
