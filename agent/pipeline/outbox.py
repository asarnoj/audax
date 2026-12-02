"""Outbox: candidates, delivery, the shelf, and the rule-based fallback dispatcher."""

from __future__ import annotations

from agent import trail

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from agent.db import Database
from agent.schedule import Schedule, utc_iso

log = logging.getLogger(__name__)
# How long something stays on the shelf when it has no date of its own (an event's or a deadline's comes first).
SHELF_DAYS = {"news": 14, "tech": 14, "ai": 14, "security": 7, "startups": 21, "insight": 30, "thought": 21, "opportunity": 30, "event": 30}
SHELF_DAYS_DEFAULT = 21

SendText = Callable[..., Awaitable[list[int]]]  # (text) -> messages.id rows
Speak = Callable[[str], Awaitable[list[int]]]  # the chat session writes and sends (docs/MODEL.md)
SendPoll = Callable[[str, list[str]], Awaitable[tuple[str, int | None]]]  # -> (poll_id, messages.id)
# Mechanical sanity bound, not UX policy (Manager owns pacing): more proactive messages than this in an hour
# means something is looping, so delivery holds (candidates stay pending) and the health check says so.
BREAKER_PER_HOUR = 6
BREAKER_KEY = "outbox.breaker"
SKIP = "SKIP"  # the chat's answer to a delivery it has already made in the conversation


class AlreadySaid(Exception):
    """Raised by the chat session when a delivery would only repeat what it already said."""


async def add_candidate(
    db: Database,
    kind: str,
    title: str,
    body: str,
    features: dict,
    url: str | None = None,
    expires_at: str | None = None,
    event_id: int | None = None,
    latest_useful: str | None = None,
) -> int:
    return await db.insert("candidates", event_id=event_id, kind=kind, title=title, body=body, url=url,
                           features=json.dumps(features, ensure_ascii=False), expires_at=expires_at, latest_useful=latest_useful)


def render(row) -> str:
    """A candidate as message text; makes sure the link is included."""
    body = row["body"].strip()
    if row["url"] and row["url"] not in body:
        body += f"\n{row['url']}"
    return body


class Outbox:
    def __init__(self, db: Database, schedule: Schedule, send_text: SendText, speak: Speak | None = None):
        self.db = db
        self.schedule = schedule
        self.send_text = send_text
        self.speak = speak  # set when the chat session exists; without it drafts are sent as-is

    async def expire(self) -> None:
        await self.db.execute(
            "UPDATE candidates SET status = 'expired', updated_at = datetime('now') "
            "WHERE status IN ('pending', 'scheduled', 'shelved') AND expires_at IS NOT NULL AND expires_at < ?",
            (utc_iso(self.schedule.now()),),
        )

    async def pending(self) -> list:
        return await self.db.fetchall("SELECT * FROM candidates WHERE status = 'pending' ORDER BY created_at")

    async def deliver(self, rows: list, along: str = "", along_refs: frozenset[str] = frozenset()) -> list[int]:
        """Sends one message carrying the given candidates and links them for replies, reactions and "why did I get this?".
        `along` is what else is due at the same moment (a reminder the owner booked): it goes in the same message, which is
        returned so the caller can mark it sent (6 Nov: the desk put a thought with a reminder, and two messages went out).

        At most once per candidate: each one is claimed (pending -> sending) before anything is written, so a second
        concurrent delivery of the same candidate finds nothing to claim. If nothing at all could be sent, the claim
        is released and the candidate waits for the next round."""
        sent = await self.db.fetchone(
            "SELECT count(*) AS n FROM messages WHERE direction = 'out' AND origin = 'proactive' AND created_at >= datetime('now', '-1 hour')"
        )
        if sent["n"] >= BREAKER_PER_HOUR:
            log.warning("delivery held: %d proactive messages in the last hour (breaker)", sent["n"])
            await self.db.kv_set(BREAKER_KEY, utc_iso(self.schedule.now()))
            return []
        from agent.beliefs import owner_is_new

        if rows and await owner_is_new(self.db):   # nothing judged for someone Audax knows nothing of yet (a friend's
            for r in rows:                          # first minutes ran on the example missions); the shelf keeps it
                if await self.db.execute_count("UPDATE candidates SET status = 'shelved', tier = 'shelf', updated_at = datetime('now') "
                                               "WHERE id = ? AND status IN ('pending', 'scheduled')", (r["id"],)):
                    await self.record(r["id"], "outbox", "shelf", "Inte skickat: Audax visste ännu inget om ägaren.", {})
            log.info("delivery held: the owner is new; %d candidate(s) to the shelf", len(rows))
            return []
        claimed = []
        for r in rows:
            if await self.db.execute_count(
                "UPDATE candidates SET status = 'sending', updated_at = datetime('now') WHERE id = ? AND status IN ('pending', 'scheduled')", (r["id"],)
            ):
                claimed.append(r)
        if len(claimed) < len(rows):
            log.warning("delivery: %d of %d candidate(s) were no longer pending, skipped", len(rows) - len(claimed), len(rows))
        rows = claimed
        if not rows:
            return []
        message_ids: list[int] = []
        try:
            message_ids = await self._send(rows, along, along_refs)
        except AlreadySaid:
            for r in rows:
                await self.db.execute("UPDATE candidates SET status = 'dropped', tier = 'drop', updated_at = datetime('now') WHERE id = ?", (r["id"],))
                await self.record(r["id"], "chat", "drop", "Redan sagt i samtalet, så inget nytt meddelande skickades.", {})
            await self._steps_done(rows, "Redan sagt i samtalet.")
            log.info("delivery: the chat had already said this; %d candidate(s) dropped", len(rows))
            return []
        except Exception:
            log.exception("delivery failed; the candidates wait for the next round")
        if not message_ids:
            for r in rows:
                await self.db.execute("UPDATE candidates SET status = 'pending' WHERE id = ? AND status = 'sending'", (r["id"],))
            return []
        from agent import refs

        await refs.link(self.db, message_ids, {f"#F{r['id']}" for r in rows})
        for r in rows:
            await self.db.execute("UPDATE candidates SET status = 'sent', updated_at = datetime('now') WHERE id = ?", (r["id"],))
            for mid in message_ids:
                await self.db.execute(
                    "INSERT OR IGNORE INTO message_candidates (message_id, candidate_id) VALUES (?, ?)", (mid, r["id"])
                )
        await self._steps_done(rows, "Sagt till ägaren.")
        log.info("delivered %d candidate(s)", len(rows))
        return message_ids

    async def _steps_done(self, rows: list, result: str) -> None:
        """A step of a plan that went out through the desk (agent/due.py) is done."""
        from agent.items import Items

        for r in rows:
            if r["kind"] == STEP and (sid := json.loads(r["features"] or "{}").get("step")):
                await Items(self.db).update(int(sid), "assistant", status="done", data={"result": result}, note="levererat")

    async def _send(self, rows: list, along: str = "", along_refs: frozenset[str] = frozenset()) -> list[int]:
        """The chat writes the message (one voice). If it can't, nothing goes out and the findings wait for the next
        round: a draft is written for the office, not for the owner, so it is never sent as it is. Only without a
        chat at all (tests, a bare engine) is the plain draft sent."""
        if self.speak is not None:
            items = "\n".join(f"- #F{r['id']} {r['title']}: {r['body'].strip()} {r['url'] or ''}".strip()
                              + (f"\n  why it was kept (for you): {why}" if (why := _why(r)) else "")
                              + (f"\n  NOT confirmed (say so): {doubt}" if (doubt := _feature(r, "unconfirmed")) else "")
                              + ("\n  a thought of the office's (say it as yourself)" if r["kind"] == "thought" else "")
                              + (f"\n  unsure (a direct question may settle it): {unsure}" if (unsure := _feature(r, "unsure")) else "")
                              + ("\n  a step of the office's plan, due now: read it and what it serves if you need the details"
                                 if r["kind"] == STEP else "")
                              + ("\n  about something they asked you to look out for: say plainly what Audax sees and what it "
                                 "doesn't, so they know what to rely on" if r["kind"] == WATCH_REPORT else "")
                              for r in rows)
            if along:
                items += "\nDue at the same moment, in the same message:\n" + along
            try:
                ids = await self.speak(
                    "Findings for the owner: one message, one line per item, links kept, each with what it is and why it is "
                    f"for them.\n{items}", about={f"#F{r['id']}" for r in rows} | set(along_refs)
                )
                if ids:
                    return ids
                log.warning("the chat wrote nothing for the delivery; it waits for the next round")
                return []
            except AlreadySaid:
                raise
            except Exception as e:
                log.warning("chat session couldn't deliver (%s); it waits for the next round", e)
                return []
        draft = render(rows[0]) if len(rows) == 1 else "\n\n".join(render(r) for r in rows)
        return await self.send_text(draft, candidate_id=rows[0]["id"] if len(rows) == 1 else None)

    async def recover(self) -> None:
        """At startup: a candidate left 'sending' by a crash is sent if a message is linked to it, else pending again."""
        await self.db.execute(
            "UPDATE candidates SET status = 'sent' WHERE status = 'sending' AND id IN (SELECT candidate_id FROM message_candidates)"
        )
        n = await self.db.execute_count("UPDATE candidates SET status = 'pending' WHERE status IN ('sending', 'checking')")
        await self.db.execute("UPDATE bookings SET status = 'planned' WHERE status = 'sending' AND message_id IS NULL")
        if n:
            log.info("outbox: %d interrupted delivery(ies) back to pending", n)

    async def set_tier(self, candidate_id: int, tier: str, status: str | None = None) -> None:
        await self.db.execute(
            "UPDATE candidates SET tier = ?, status = COALESCE(?, status), updated_at = datetime('now') WHERE id = ?",
            (tier, status, candidate_id),
        )
        if status == "shelved":   # everything on the shelf has a best-before date
            row = await self.db.fetchone("SELECT kind, expires_at FROM candidates WHERE id = ?", (candidate_id,))
            if row and not row["expires_at"]:
                days = SHELF_DAYS.get(row["kind"], SHELF_DAYS_DEFAULT)
                await self.db.execute("UPDATE candidates SET expires_at = ? WHERE id = ?",
                                      (utc_iso(datetime.now(timezone.utc) + timedelta(days=days)), candidate_id))

    async def expire_shelf(self) -> int:
        """What is past its best-before date leaves the shelf (it is still in the history)."""
        n = await self.db.execute_count(
            "UPDATE candidates SET status = 'expired', updated_at = datetime('now') WHERE status = 'shelved' AND expires_at IS NOT NULL AND expires_at < ?",
            (utc_iso(datetime.now(timezone.utc)),))
        if n:
            log.info("shelf: %d past their date", n)
        return n

    async def record(self, candidate_id: int, module: str, tier: str, reason: str, context: dict) -> None:
        await self.db.insert("decisions", candidate_id=candidate_id, module=module, tier=tier, reason=reason,
                             context=json.dumps(context, ensure_ascii=False))

    async def peek_shelf(self, limit: int = 12, about: str | None = None) -> list:
        """What is saved for later, newest first, without changing anything (optionally only what matches `about`)."""
        rows = await self.db.fetchall("SELECT * FROM candidates WHERE status = 'shelved' ORDER BY updated_at DESC LIMIT 60")
        if about:
            words = [w for w in about.casefold().split() if len(w) > 2]
            rows = [r for r in rows if any(w in f"{r['title']} {r['body']} {r['kind']}".casefold() for w in words)] or rows
        return rows[:limit]

    async def mark_pulled(self, ids: list[int]) -> int:
        """The owner has been told about these: off the shelf, and a positive signal."""
        n = 0
        for cid in ids:
            if await self.db.execute_count(
                "UPDATE candidates SET status = 'pulled', updated_at = datetime('now') WHERE id = ? AND status = 'shelved'", (cid,)
            ):
                await self.db.insert("feedback", candidate_id=cid, signal="shelf_pull", value="pulled")
                n += 1
        if n:
            await trail.emit("pull", "assistant", n=n)
        return n

    async def pull_shelf(self, limit: int = 8) -> list:
        """What the shelf returns when the owner asks what's new: newest shelved items first. Pulled items count as a positive signal."""
        rows = await self.db.fetchall(
            "SELECT * FROM candidates WHERE status = 'shelved' ORDER BY updated_at DESC LIMIT ?", (limit,)
        )
        for r in rows:
            await self.db.execute("UPDATE candidates SET status = 'pulled', updated_at = datetime('now') WHERE id = ?", (r["id"],))
            await self.db.insert("feedback", candidate_id=r["id"], signal="shelf_pull", value="pulled")
        if rows:
            await trail.emit("pull", "assistant", n=len(rows))
        return rows


class FallbackDispatcher:
    """Rule-based dispatcher used when Claude is unavailable (quota paused, errors).

    Only what the owner must know before Claude is likely back goes out (agent/timing.py).
    """

    MODULE = "fallback@1"

    def __init__(self, outbox: Outbox):
        self.outbox = outbox

    async def run(self, busy: bool, context: str) -> None:
        from agent import timing

        soon = self.outbox.schedule.now() + timing.FALLBACK
        rows = [r for r in await self.outbox.pending() if (latest := timing.of(r)) is not None and latest <= soon]
        if not rows:
            return
        for r in rows:
            await self.outbox.set_tier(r["id"], "now")
            await self.outbox.record(r["id"], self.MODULE, "nu", "Reserv: Claude var otillgänglig, så bara det du behövde veta innan dess skickades.", {"availability": context})
        await self.outbox.deliver(rows)  # the rest stays undecided; the desk tries again when Claude is back


async def reopen_shelf(db: Database, key: str, note: str) -> int:
    """Once: what is on the shelf and still current, medium or high, goes back to the desk to be judged again. It was
    shelved under rules that have changed (omgång 12: "don't disturb", "unsure"); the desk may gather it, send it or
    let it go."""
    if await db.kv_get(f"reopened.{key}"):
        return 0
    await db.kv_set(f"reopened.{key}", True)
    rows = await db.fetchall(
        "SELECT id, features FROM candidates WHERE status = 'shelved' AND (expires_at IS NULL OR expires_at > ?) "
        "AND json_extract(features, '$.relevance') IN ('medium', 'high')", (utc_iso(datetime.now(timezone.utc)),))
    for r in rows:
        features = json.loads(r["features"] or "{}")
        features["returned"] = note
        await db.execute("UPDATE candidates SET status = 'pending', features = ?, updated_at = datetime('now') WHERE id = ?",
                         (json.dumps(features, ensure_ascii=False), r["id"]))
    return len(rows)


STEP = "step"   # a step of a plan for the owner, offered to the desk when its date comes (agent/due.py)
WATCH_REPORT = "watch_report"   # how something the owner asked to be looked out for is watched, or that it can't be (agent/wanted.py)


def _feature(row, key: str) -> str:
    try:
        return (json.loads(row["features"] or "{}").get(key) or "").strip()
    except ValueError:
        return ""


def _why(row) -> str:
    return _feature(row, "reason")
