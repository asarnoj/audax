"""A call the rules turn down reads as an error to the role, not as a receipt (agent/tools.py, _refused)."""

import pytest

from agent import docket
from agent.db import Database
from agent.office_tools import build_office_tools


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.open()
    yield d
    await d.close()


async def test_an_answer_without_its_off_list_is_an_error_and_a_right_one_is_not(db, tmp_path, monkeypatch):
    from agent import office_tools

    captured = {}

    def capture(name, version="1.0.0", tools=None):
        captured.update({t.name: t for t in tools or []})
        return {"type": "sdk", "name": name, "instance": None}

    monkeypatch.setattr(office_tools, "create_sdk_mcp_server", capture)
    await docket.raise_point(db, "assistant", "audit:assistant", "audit", "Genomläsningen: 1 sak", "\n".join(docket.numbered(["a: x · men: y"])))
    pid = (await docket.open_points(db, "assistant"))[0]["id"]
    build_office_tools(db, "assistant", memory=tmp_path)
    bad = await captured["answer"].handler({"id": f"D{pid}", "decision": "done", "note": "redan struken"})
    assert bad.get("is_error") and "Not answered" in bad["content"][0]["text"]
    good = await captured["answer"].handler({"id": f"D{pid}", "decision": "done", "note": "redan struken", "off": [1]})
    assert not good.get("is_error") and (await docket.get(db, pid))["status"] == "answered"
