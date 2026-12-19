"""SQLite usage log and external spending. It never stores prompt or reply text."""

import sqlite3
import threading
from datetime import datetime, timezone

COLUMNS = (
    "id", "created_at", "app", "declared_class", "data_class", "class_reason", "requested_model", "tier",
    "tier_reason", "jev_reasoning", "jev_pii", "reasoning_threshold", "model", "supplier", "stream", "status",
    "outcome", "prompt_tokens", "completion_tokens", "cost_usd", "first_token_ms", "total_ms",
)


class BudgetExceeded(Exception):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Store:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(f"CREATE TABLE IF NOT EXISTS requests ({', '.join(COLUMNS)}, PRIMARY KEY (id))")
        self._db.execute("CREATE TABLE IF NOT EXISTS spend "
                         "(id TEXT PRIMARY KEY, month TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL)")

    def record(self, **row):
        if unknown := set(row) - set(COLUMNS):
            raise ValueError(f"unknown columns {unknown}")
        with self._lock:
            self._db.execute(f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                             tuple(row.values()))

    def add_advice(self, request_id: str, pii: float, reasoning: float):
        """Fill in advice that arrived after the request was logged."""
        with self._lock:
            self._db.execute("UPDATE requests SET jev_pii = ?, jev_reasoning = ? WHERE id = ?",
                             (pii, reasoning, request_id))

    def requests(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM requests ORDER BY rowid")]

    def reserve(self, request_id: str, model: str, worst_usd: float, cap_usd: float):
        """Hold the worst-case cost. The lock makes check and insert one step."""
        month = utc_now().strftime("%Y-%m")
        with self._lock:
            spent = self._spent(month)
            if spent + worst_usd > cap_usd:
                raise BudgetExceeded(
                    f"external monthly cap is ${cap_usd:.2f}; ${spent:.4f} is used or held and this request "
                    f"could cost ${worst_usd:.4f}")
            self._db.execute("INSERT INTO spend VALUES (?, ?, ?, ?)", (request_id, month, model, worst_usd))

    def settle(self, request_id: str, actual_usd: float):
        with self._lock:
            self._db.execute("UPDATE spend SET usd = ? WHERE id = ?", (actual_usd, request_id))

    def spent_this_month(self) -> float:
        with self._lock:
            return self._spent(utc_now().strftime("%Y-%m"))

    def _spent(self, month: str) -> float:
        return self._db.execute("SELECT COALESCE(SUM(usd), 0) FROM spend WHERE month = ?", (month,)).fetchone()[0]

    def close(self):
        with self._lock:
            self._db.close()
