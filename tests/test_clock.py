"""One clock: the database's datetime('now') and date('now') follow Python's clock (omgång 19, steg 0)."""

from datetime import UTC, datetime

import agent.db as dbmod
from agent.db import Database


AT = [datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)]


class Fixed(datetime):
    @classmethod
    def now(cls, tz=None):
        return AT[0].astimezone(tz) if tz else AT[0].replace(tzinfo=None)


async def test_sql_now_follows_python_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "datetime", Fixed)
    AT[0] = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        await db.kv_set("k", 1)   # a column default: datetime('now')
        row = await db.fetchone("SELECT updated_at, datetime('now', '-1 day') AS y, date('now') AS d, "
                                "datetime('2026-05-06 07:08:09', '+1 hour') AS other FROM kv WHERE key = 'k'")
        assert row["updated_at"] == "2030-01-02 03:04:05"
        assert row["y"] == "2030-01-01 03:04:05"
        assert row["d"] == "2030-01-02"
        assert row["other"] == "2026-05-06 08:08:09"   # what isn't 'now' is the real function
        AT[0] = datetime(2031, 6, 7, 8, 9, 10, tzinfo=UTC)   # the same statement again sees the clock move
        assert (await db.fetchone("SELECT date('now') AS d"))["d"] == "2031-06-07"
        assert (await db.fetchone("SELECT count(*) AS n FROM kv WHERE updated_at >= datetime('now', '-1 day')"))["n"] == 0
    finally:
        await db.close()


async def test_sql_now_is_real_time_by_default(tmp_path):
    db = Database(tmp_path / "b.db")
    await db.open()
    try:
        row = await db.fetchone("SELECT datetime('now') AS n")
        assert abs((datetime.strptime(row["n"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()) < 5
    finally:
        await db.close()
