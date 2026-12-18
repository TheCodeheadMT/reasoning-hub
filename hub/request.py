"""Validate a chat request and rebuild it from known fields only."""

import json

MAX_BODY_BYTES = 2 * 1024 * 1024
# Copied to the model as they are.
PASSED = ("messages", "temperature", "top_p", "stop", "seed", "presence_penalty", "frequency_penalty",
          "tools", "tool_choice", "parallel_tool_calls", "response_format")
# Accepted but not passed on: they describe the user or the app.
DROPPED = ("user", "metadata", "store", "safety_identifier", "prompt_cache_key")
HANDLED = ("model", "stream", "stream_options", "max_tokens", "max_completion_tokens", "n")


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


async def read_json(request) -> dict:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise BadRequest("request body is too large", 413)
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks))
    except (ValueError, RecursionError):
        raise BadRequest("request body is not valid JSON") from None
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")
    return body


def validate(body: dict) -> None:
    if unknown := set(body) - set(PASSED) - set(DROPPED) - set(HANDLED):
        raise BadRequest(f"unsupported fields: {', '.join(sorted(unknown))}")
    if not isinstance(body.get("model"), str):
        raise BadRequest("model is required")
    if not isinstance(body.get("stream", False), bool):
        raise BadRequest("stream must be true or false")
    if body.get("n") not in (None, 1):
        raise BadRequest("n must be 1")
    options = body.get("stream_options")
    if options is not None and not isinstance(options, dict):
        raise BadRequest("stream_options must be an object")
    # Numbers must be numbers: the data rule does not scan these fields for text.
    for name in ("temperature", "top_p", "seed", "presence_penalty", "frequency_penalty"):
        value = body.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise BadRequest(f"{name} must be a number")
    if not isinstance(body.get("parallel_tool_calls", True), (bool, type(None))):
        raise BadRequest("parallel_tool_calls must be true or false")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BadRequest("messages must be a non-empty list")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise BadRequest("each message must be an object with a role")
        if not isinstance(message.get("content"), (str, list, type(None))):
            raise BadRequest("message content must be text or a list of parts")
    for name in ("max_tokens", "max_completion_tokens"):
        value = body.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            raise BadRequest(f"{name} must be a positive integer")


def output_limit(body: dict, cap: int) -> int:
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or cap
    return min(asked, cap)


def upstream_body(body: dict, model: str, max_tokens_field: str, max_tokens: int) -> dict:
    sent = {name: body[name] for name in PASSED if body.get(name) is not None}
    sent.update({"model": model, max_tokens_field: max_tokens})
    if body.get("stream"):
        sent.update(stream=True, stream_options={"include_usage": True})
    return sent
