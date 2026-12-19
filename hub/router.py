"""Tier choice: Open-Jev's advice, and the simple rule used when it has none."""

import asyncio
import logging
import re
from dataclasses import dataclass

import httpx

from .config import Router
from .dataclass_rules import render

log = logging.getLogger("hub.router")

QUESTIONS = {
    "pii": {"type": "noul", "instructions":
            "Does this text contain personal information about a specific real person, such as a name with "
            "contact details, grades, health, discipline or an ID number?"},
    "reasoning": {"type": "noul", "instructions":
                  "Does answering the user's latest request well need multi-step reasoning, such as a proof, "
                  "design, critique, plan or debugging?"},
}

_REASONING = re.compile(
    r"\b(prove|proof|derive|design|critique|debug|optimi[sz]e|step[- ]by[- ]step|trade-?offs?|"
    r"plan|analy[sz]e|evaluate|compare|why does|root cause)\b", re.I)


@dataclass(frozen=True)
class Advice:
    pii: float
    reasoning: float
    trimmed: bool


def last_user_text(body: dict) -> str:
    for message in reversed(body["messages"]):
        if message.get("role") == "user":
            return render({"messages": [message]})[0].removeprefix("user: ")
    return ""


def simple_rule(body: dict) -> str:
    text = last_user_text(body)
    return "hub-reasoning" if len(text) >= 20 and _REASONING.search(text) else "hub-document"


def excerpt(body: dict, limit: int) -> tuple[str, bool]:
    text = render(body)[0]
    if len(text) <= limit:
        return text, False
    return last_user_text(body)[-limit:], True


class OpenJev:
    """Client for a server that answers one request at a time and cannot be cancelled."""

    def __init__(self, settings: Router, transport=None):
        self.settings = settings
        self._client = httpx.AsyncClient(transport=transport, timeout=120)
        self._lock = asyncio.Lock()
        self._running: set[asyncio.Task] = set()
        self._later: set[asyncio.Task] = set()

    async def ask(self, body: dict, wait: float) -> Advice | None:
        """Return advice, or None if it does not arrive within `wait` seconds."""
        text, trimmed = excerpt(body, self.settings.max_chars)
        deadline = asyncio.get_running_loop().time() + wait
        try:
            await asyncio.wait_for(self._lock.acquire(), wait)
        except asyncio.TimeoutError:
            return None
        # The call keeps the lock until Open-Jev really finishes, even if this caller gives up.
        task = asyncio.create_task(self._call(text, trimmed))
        self._running.add(task)
        task.add_done_callback(self._finished)
        remaining = max(deadline - asyncio.get_running_loop().time(), 0.001)
        done, _ = await asyncio.wait({task}, timeout=remaining)
        return task.result() if done else None

    def ask_later(self, body: dict, report):
        """Ask without making the caller wait. Skipped when Open-Jev is busy, so no backlog can build up."""
        if self._lock.locked() or self._later:
            return

        async def ask_and_report():
            if advice := await self.ask(body, 120):
                report(advice)

        task = asyncio.create_task(ask_and_report())
        self._later.add(task)
        task.add_done_callback(self._later.discard)

    def _finished(self, task):
        self._running.discard(task)
        self._lock.release()

    async def _call(self, text: str, trimmed: bool) -> Advice | None:
        try:
            reply = await self._client.post(self.settings.url, json={"state": text, "questions": QUESTIONS})
            reply.raise_for_status()
            answers = reply.json()["answers"]
            values = [answers[name]["noul"] for name in ("pii", "reasoning")]
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in values):
                raise ValueError("probability outside 0 to 1")
            return Advice(values[0], values[1], trimmed)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            log.warning("Open-Jev gave no usable answer: %s", type(error).__name__)
            return None

    async def close(self):
        for group in (list(self._later), list(self._running)):
            for task in group:
                task.cancel()
            await asyncio.gather(*group, return_exceptions=True)
        await self._client.aclose()
