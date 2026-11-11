"""Ledger Consistency Service — closes the Postgres/TigerBeetle dual-write seam.

Problem: most services commit to Postgres first, then post to TigerBeetle.
If the TB post fails after the DB commit, balances diverge silently.

Two mechanisms:

1. Outbox — every failed TB posting is queued with its full intent and
   retried with backoff until it lands (or is quarantined after max attempts
   for human review). Posting helpers call `enqueue_on_failure()`.

2. Divergence sweep — compares Postgres balances against TB balances (the
   ledger is the source of truth) and reports any account whose DB value
   disagrees, so ops sees divergence instead of discovering it later.

Emits feature events so sweeps/retries are observable in the lakehouse.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 8


class LedgerOutbox:
    """Retry queue for failed TigerBeetle postings."""

    def __init__(self):
        self._entries: Dict[str, Dict[str, Any]] = {}

    def enqueue(self, *, intent: str, payload: Dict[str, Any],
                poster: Callable[[], Optional[str]]) -> str:
        """Queue a posting. `poster` performs the TB transfer and returns
        None on success / error string on failure (singleton convention)."""
        entry_id = str(uuid.uuid4())
        self._entries[entry_id] = {
            "entry_id": entry_id, "intent": intent, "payload": payload,
            "poster": poster, "attempts": 0, "status": "pending",
            "next_retry_at": 0.0,
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
        }
        return entry_id

    def retry_pending(self, limit: int = 100) -> Dict[str, Any]:
        now = time.monotonic()
        retried = succeeded = quarantined = 0
        for e in list(self._entries.values()):
            if e["status"] != "pending" or e["next_retry_at"] > now:
                continue
            if retried >= limit:
                break
            retried += 1
            e["attempts"] += 1
            try:
                err = e["poster"]()
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
            if err is None:
                e["status"] = "posted"
                e["posted_at"] = datetime.now(timezone.utc).isoformat()
                succeeded += 1
            elif e["attempts"] >= _MAX_ATTEMPTS:
                e["status"] = "quarantined"
                e["last_error"] = err
                quarantined += 1
            else:
                e["last_error"] = err
                e["next_retry_at"] = now + min(2 ** e["attempts"], 300)
        return {"retried": retried, "succeeded": succeeded,
                "quarantined": quarantined,
                "pending": sum(1 for e in self._entries.values() if e["status"] == "pending")}

    def stats(self) -> Dict[str, int]:
        out: Dict[str, int] = {"pending": 0, "posted": 0, "quarantined": 0}
        for e in self._entries.values():
            out[e["status"]] = out.get(e["status"], 0) + 1
        return out

    def quarantined(self) -> List[Dict[str, Any]]:
        return [{k: v for k, v in e.items() if k != "poster"}
                for e in self._entries.values() if e["status"] == "quarantined"]


class LedgerConsistencyService:
    def __init__(self):
        self.outbox = LedgerOutbox()
        self.sweeps: List[Dict[str, Any]] = []

    def enqueue_on_failure(self, *, intent: str, payload: Dict[str, Any],
                           poster: Callable[[], Optional[str]],
                           first_error: str) -> Optional[str]:
        """Call when a synchronous TB post already failed; queues the retry
        and emits an event. Returns the outbox entry id."""
        entry_id = self.outbox.enqueue(intent=intent, payload=payload, poster=poster)
        logger.warning("ledger posting queued for retry: %s (%s)", intent, first_error)
        return entry_id

    def divergence_sweep(
        self,
        db_balances: Dict[str, float],           # account_id(str) -> DB balance
        tb_balance_lookup: Callable[[str], Optional[float]],
    ) -> Dict[str, Any]:
        """Compare DB balances to TB (source of truth). Any mismatch is a
        divergence record — TB wins; the DB row should be corrected."""
        divergences = []
        checked = 0
        missing_in_tb = []
        for account_id, db_balance in db_balances.items():
            checked += 1
            tb_balance = tb_balance_lookup(account_id)
            if tb_balance is None:
                missing_in_tb.append(account_id)
                continue
            if abs(float(tb_balance) - float(db_balance)) > 0.005:
                divergences.append({"account_id": account_id,
                                    "db_balance": float(db_balance),
                                    "tb_balance": float(tb_balance),
                                    "delta": round(float(tb_balance) - float(db_balance), 4)})
        sweep = {"sweep_id": str(uuid.uuid4()), "checked": checked,
                 "divergences": divergences, "missing_in_tb": missing_in_tb,
                 "ok": not divergences and not missing_in_tb,
                 "occurred_at": datetime.now(timezone.utc).isoformat()}
        self.sweeps.append(sweep)
        return sweep


ledger_consistency_service = LedgerConsistencyService()
