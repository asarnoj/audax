"""How the office's own contacts landed (agent/outcomes.py): graded once they have settled, by what the owner wrote."""

from datetime import UTC, datetime, timedelta

from agent import outcomes
from agent.claude_gate import RunResult
from agent.db import Database


class Gate:
    def __init__(self, verdicts):
        self.verdicts, self.prompts = verdicts, []

    async def run(self, task):
        self.prompts.append(task.prompt)
        return RunResult(text="", structured={"contacts": self.verdicts(task.prompt)}, run_id=None)


async def _msg(db, direction, text, at, origin="proactive"):
    return await db.insert("messages", telegram_message_id=0, direction=direction, text=text, origin=origin,
                           created_at=at.strftime("%Y-%m-%d %H:%M:%S"))


async def test_settled_contacts_are_graded_once_with_the_owner_s_own_marks(tmp_path):
    db = Database(tmp_path / "a.db")
    await db.open()
    try:
        now = datetime(2030, 1, 10, 22, 0, tzinfo=UTC)
        old = await _msg(db, "out", "En praktik hos X", now - timedelta(days=4))
        await _msg(db, "out", "del två", now - timedelta(days=4) + timedelta(minutes=1))   # one contact, sent in parts
        reply = await _msg(db, "in", "Den vill jag söka", now - timedelta(days=4) + timedelta(hours=2), origin=None)
        fresh = await _msg(db, "out", "Ett event i morgon", now - timedelta(days=1))
        await db.insert("feedback", message_id=old, signal="reaction", value="👍")
        gate = Gate(lambda p: [{"contact": old, "ordered": False, "label": "useful", "reply": reply,
                                "action": "ska söka", "why": "vill söka"}])
        assert await outcomes.grade(db, gate, now) == 1
        prompt = gate.prompts[0]
        assert f"GRADE C{old}" in prompt and "del två" in prompt and "[reaction: 👍]" in prompt
        assert f"GRADE C{fresh}" not in prompt   # not settled yet: the owner may still answer
        row = await db.fetchone("SELECT * FROM outcomes WHERE contact = ?", (old,))
        assert (row["label"], row["reply"], row["action"]) == ("useful", reply, "ska söka")
        assert await outcomes.grade(db, gate, now) == 0 and len(gate.prompts) == 1   # graded once
        report = await outcomes.report(db, now=now)
        assert "useful 1" in report and "Handlingar i världen: 1" in report
    finally:
        await db.close()


async def test_a_verdict_for_something_not_asked_is_not_kept(tmp_path):
    db = Database(tmp_path / "b.db")
    await db.open()
    try:
        now = datetime(2030, 1, 10, 22, 0, tzinfo=UTC)
        c = await _msg(db, "out", "Något", now - timedelta(days=5))
        gate = Gate(lambda p: [{"contact": c + 99, "ordered": False, "label": "useful", "reply": None, "action": None, "why": "x"},
                               {"contact": c, "ordered": False, "label": "great", "reply": None, "action": None, "why": "x"}])
        assert await outcomes.grade(db, gate, now) == 0   # waits for the next night
    finally:
        await db.close()


def test_the_estimate_starts_neutral_and_narrows_with_evidence():
    assert outcomes.estimate(0, 0)[0] == 0.5
    wide, narrow = outcomes.estimate(1, 2), outcomes.estimate(10, 20)
    assert wide[2] - wide[1] > narrow[2] - narrow[1]
