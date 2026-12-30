"""Changing the permission mode of a session, before, between and during its runs."""

from __future__ import annotations

import pytest

from tests.fakes import ScriptedClient, text_message, tool_message
from tests.test_server.conftest import create_session, run_message, wait_for


def write(name: str):
    return tool_message(("write_file", {"path": name, "content": "x"}))


def switch(client, session: str, mode: str):
    return client.patch(f"/v1/sessions/{session}", json={"permission_mode": mode})


def pending(client, session: str) -> list[dict]:
    return client.get(f"/v1/sessions/{session}/approvals", params={"status": "pending"}).json()["approvals"]


def test_switching_in_the_middle_of_a_run_lets_it_go_on_without_questions(make_client, provider, workspace):
    with make_client(allow_full_auto=True) as client:
        session = create_session(client)["id"]
        provider.script(session, ScriptedClient(write("1.txt"), write("2.txt"), text_message("done")))
        client.post(f"/v1/sessions/{session}/messages", json={"text": "go"})
        asked = wait_for(lambda: pending(client, session), what="the first question")
        assert len(asked) == 1 and not (workspace / "1.txt").exists()

        changed = switch(client, session, "full_auto")
        assert changed.status_code == 200 and changed.json()["spec"]["permission_mode"] == "full_auto"
        wait_for(lambda: client.get(f"/v1/sessions/{session}").json()["state"] == "idle", what="the run to end")
        assert (workspace / "1.txt").exists() and (workspace / "2.txt").exists()

        answers = client.get(f"/v1/sessions/{session}/approvals").json()["approvals"]
        assert [a["status"] for a in answers] == ["approved"]  # one question, and none for the second file
        audit = client.get(f"/v1/sessions/{session}/audit").json()
        assert audit["verified"] and any(r["type"] == "permission.mode_changed" for r in audit["records"])


def test_and_back_again(make_client, provider, workspace):
    with make_client(allow_full_auto=True) as client:
        session = create_session(client, permission_mode="full_auto")["id"]
        provider.script(session, ScriptedClient(write("1.txt"), text_message("done"), write("2.txt"), text_message("done")))
        run_message(client, session)
        assert (workspace / "1.txt").exists() and pending(client, session) == []
        switch(client, session, "default")
        client.post(f"/v1/sessions/{session}/messages", json={"text": "go"})
        wait_for(lambda: pending(client, session), what="a question")
        assert not (workspace / "2.txt").exists()


def test_the_mode_outlives_the_runtime_and_the_server(make_client, provider, workspace):
    with make_client(allow_full_auto=True) as client:
        session = create_session(client)["id"]
        assert switch(client, session, "full_auto").status_code == 200  # nothing is loaded yet
    with make_client(allow_full_auto=True) as client:
        provider.script(session, ScriptedClient(write("1.txt"), text_message("done")))
        run_message(client, session)
        assert (workspace / "1.txt").exists()


def test_the_operator_has_the_last_word(client):
    session = create_session(client)["id"]
    refused = switch(client, session, "full_auto")
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "unattended_disabled"
    assert client.get(f"/v1/sessions/{session}").json()["spec"]["permission_mode"] == "default"
    assert switch(client, session, "plan").status_code == 200


@pytest.mark.parametrize("body", [{}, {"permission_mode": "yolo"}, {"permission_mode": "plan", "cwd": "/"}, {"permission_mode": None}])
def test_nothing_else_can_be_changed(client, body):
    session = create_session(client)["id"]
    assert client.patch(f"/v1/sessions/{session}", json=body).status_code == 422
    assert client.patch("/v1/sessions/000000000000", json={"permission_mode": "plan"}).status_code == 404
