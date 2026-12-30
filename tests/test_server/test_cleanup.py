"""Deleting old events: what goes, what must stay, and streams that ask for what is gone."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import pytest

from seawall.server.store import SessionRow, SessionStore
from tests.fakes import ScriptedClient, text_message
from tests.test_server.conftest import GatedClient, create_session, parse_sse, run_message, wait_for

DAY = 86400.0


@pytest.fixture
async def store(tmp_path):
    store = SessionStore(tmp_path / "server.db")
    await store.open()
    yield store
    await store.close()


async def session_with_events(store: SessionStore, session_id: str, count: int, *, state: str = "idle") -> None:
    now = time.time()
    await store.create_session(SessionRow(session_id, None, "/w", state, {}, now, now))
    for number in range(count):
        await store.append_event(session_id, "status", {"n": number})


def age(path, days: float, where: str = "1") -> None:
    """Make stored events and runs look ``days`` old."""
    with sqlite3.connect(path) as conn:
        conn.execute(f"UPDATE events SET ts = ts - ? WHERE {where}", (days * DAY,))
        conn.execute("UPDATE runs SET created_at = created_at - ?, finished_at = finished_at - ?", (days * DAY, days * DAY))
    conn.close()


async def seqs(store: SessionStore, session_id: str) -> list[int]:
    return [event.seq for event in await store.events_after(session_id, 0)]


# --- the database -------------------------------------------------------------------------------


async def test_only_events_older_than_the_cutoff_go(store):
    await session_with_events(store, "a" * 12, 6)
    age(store.path, 10, "seq <= 4")
    assert await store.delete_events_before(time.time() - 7 * DAY) == 4
    assert await seqs(store, "a" * 12) == [5, 6]
    assert await store.delete_events_before(time.time() - 7 * DAY) == 0


async def test_the_last_event_stays_so_that_numbers_are_never_reused(store):
    await session_with_events(store, "a" * 12, 5)
    await session_with_events(store, "b" * 12, 1)
    age(store.path, 100)
    assert await store.delete_events_before(time.time()) == 4
    assert await seqs(store, "a" * 12) == [5] and await seqs(store, "b" * 12) == [1]
    assert (await store.append_event("a" * 12, "status", {}))[0] == 6


@pytest.mark.parametrize("state", ["queued", "running"])
async def test_a_session_with_a_run_in_progress_is_left_alone(store, state):
    await session_with_events(store, "a" * 12, 3, state=state)
    age(store.path, 100)
    assert await store.delete_events_before(time.time()) == 0
    assert await seqs(store, "a" * 12) == [1, 2, 3]


async def test_a_call_deletes_no_more_than_its_limit(store):
    await session_with_events(store, "a" * 12, 10)
    age(store.path, 100)
    assert [await store.delete_events_before(time.time(), limit=4) for _ in range(4)] == [4, 4, 1, 0]


async def test_a_database_from_before_this_feature_opens_and_can_be_cleaned(tmp_path):
    first = SessionStore(tmp_path / "old.db")
    await first.open()
    await session_with_events(first, "a" * 12, 3)
    await first.close()
    with sqlite3.connect(first.path) as conn:
        conn.execute("DROP INDEX events_by_time")
    conn.close()
    age(first.path, 100)
    second = SessionStore(first.path)
    await second.open()
    try:
        assert await second.delete_events_before(time.time()) == 2
    finally:
        await second.close()


# --- the service --------------------------------------------------------------------------------


def stored(config) -> int:
    with sqlite3.connect(config.db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    conn.close()
    return count


def test_events_are_kept_unless_the_operator_says_otherwise(make_client, config):
    with make_client(cleanup_interval_seconds=0.02) as client:
        run_message(client, create_session(client)["id"])
        before = stored(config)
        age(config.db_path, 1000)
        time.sleep(0.2)
        assert stored(config) == before > 1


def test_a_running_server_deletes_old_events_and_the_conversation_stays(make_client, provider, config):
    with make_client(keep_events_days=30, cleanup_interval_seconds=0.05) as client:
        session = create_session(client)["id"]
        first = run_message(client, session)
        kept = stored(config)
        time.sleep(0.2)
        assert stored(config) == kept  # they are new

        age(config.db_path, 31)
        wait_for(lambda: stored(config) == 1, what="the old events to be deleted")
        messages = client.get(f"/v1/sessions/{session}/messages").json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]

        # a client that asks for the old run gets an end, not a stream that waits for ever
        url = f"/v1/sessions/{session}/events"
        old = parse_sse(client.get(url, params={"until_run": first["run_id"], "after": kept}).text)
        assert old == []

        # and the next run works and is numbered on from where the old one stopped
        provider.script(session, ScriptedClient(text_message("again")))
        second = run_message(client, session)
        events = parse_sse(client.get(url, params={"until_run": second["run_id"], "after": kept}).text)
        assert [e["data"]["seq"] for e in events] == list(range(kept + 1, kept + 1 + len(events)))
        assert events[-1]["event"] == "run.finished"


def test_a_stream_of_a_recent_or_unfinished_run_still_waits_for_its_end(make_live, provider):
    server = make_live(keep_events_days=30, cleanup_interval_seconds=0.05)
    model = GatedClient("slow answer")
    with server.http() as http:
        session = create_session(http)["id"]
        provider.script(session, model)
        run = http.post(f"/v1/sessions/{session}/messages", json={"text": "hi"}).json()
        assert model.started.wait(5)
        with http.stream("GET", run["events_url"]) as stream:
            model.release()
            events = parse_sse("".join(stream.iter_text()))
    assert events[-1]["event"] == "run.finished"


def test_a_failed_clean_up_is_tried_again(make_client, config, monkeypatch, caplog):
    original, calls = SessionStore.delete_events_before, []

    async def flaky(self, cutoff, **kwargs):
        calls.append(cutoff)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return await original(self, cutoff, **kwargs)

    monkeypatch.setattr(SessionStore, "delete_events_before", flaky)
    with make_client(keep_events_days=1, cleanup_interval_seconds=0.05) as client:
        run_message(client, create_session(client)["id"])
        age(config.db_path, 2)
        wait_for(lambda: stored(config) == 1, what="the second attempt")
    assert "trying again later" in caplog.text


async def test_shutting_down_ends_the_clean_up(config, provider):
    from dataclasses import replace

    from seawall.server.manager import SessionManager

    store = SessionStore(config.db_path)
    await store.open()
    manager = SessionManager(replace(config, keep_events_days=1), store, client_factory=provider)
    await manager.recover()
    assert any(task.get_name() == "clean-up" for task in asyncio.all_tasks())
    await manager.shutdown()
    await store.close()
    assert not any(task.get_name() == "clean-up" for task in asyncio.all_tasks())
