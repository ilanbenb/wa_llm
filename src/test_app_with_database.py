"""
Runs the migrations and the real app against a real Postgres database.

The other tests replace the database, so they cannot notice a dependency update that
stops the app at startup or makes it reject a value it should store. Only WhatsApp,
Anthropic and Voyage are replaced here, by StubServices.

Set TEST_DB_URI to run these tests. They create their own database on that server and
remove it afterwards.
"""

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from typing import Any
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import URL, make_url

from test_utils.stub_services import (
    BOT_NUMBER,
    LLM_TEXT,
    OWNER_JID,
    SYNCED_GROUP_JID,
    SYNCED_GROUP_NAME,
    TOPIC_SUBJECT,
    TOPIC_SUMMARY,
    StubServices,
)

ROOT = Path(__file__).resolve().parents[1]
# The daily summary skips groups with fewer new messages.
MESSAGES_FOR_A_SUMMARY = 15

pytestmark = pytest.mark.asyncio(loop_scope="module")


@dataclass
class RunningApp:
    client: httpx.AsyncClient
    db: asyncpg.Connection
    stubs: StubServices

    async def post(self, path: str, body: dict[str, Any] | None = None) -> None:
        response = await self.client.post(path, json=body)
        assert response.status_code == 200, f"{path} returned {response.status_code}"

    async def receive_message(self, group_jid: str, text: str) -> None:
        """Deliver a group message to the app, as the WhatsApp gateway does."""
        payload = {
            "id": uuid4().hex,
            "chat_id": group_jid,
            "from": "15552222222@s.whatsapp.net",
            "from_name": "Tester",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "body": text,
        }
        await self.post(
            "/webhook", {"event": "message", "device_id": "stub", "payload": payload}
        )

    async def group_value(self, group_jid: str, column: str) -> Any:
        return await self.db.fetchval(
            f'SELECT {column} FROM "group" WHERE group_jid = $1', group_jid
        )

    def sent_to(self, group_jid: str) -> list[str]:
        return [text for phone, text in self.stubs.sent_messages if phone == group_jid]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def database() -> AsyncIterator[URL]:
    uri = os.getenv("TEST_DB_URI")
    if not uri:
        reason = "TEST_DB_URI is not set, so there is no Postgres to test against"
        if os.getenv("CI"):
            pytest.fail(f"{reason}. These tests must not be skipped in CI.")
        pytest.skip(f"{reason}. See the README.")

    server = make_url(uri)
    name = f"wa_llm_test_{uuid4().hex}"
    admin = await asyncpg.connect(_asyncpg_dsn(server))
    try:
        await admin.execute(f"CREATE DATABASE {name}")
        try:
            yield server.set(database=name, drivername="postgresql+asyncpg")
        finally:
            await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    finally:
        await admin.close()


@pytest.fixture(scope="module")
def stubs() -> Iterator[StubServices]:
    with StubServices() as server:
        Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def app(
    database: URL, stubs: StubServices, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[RunningApp]:
    port = _free_port()
    # Only PATH is inherited, so a developer's own settings and keys stay out.
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(ROOT / "app"), str(ROOT / "src")]),
        "PORT": str(port),
        "DB_URI": database.render_as_string(hide_password=False),
        "WHATSAPP_HOST": stubs.url,
        "ANTHROPIC_BASE_URL": stubs.url,
        "ANTHROPIC_API_KEY": "not-a-real-key",
        "VOYAGE_BASE_URL": stubs.url,
        "VOYAGE_API_KEY": "not-a-real-key",
        "LOGFIRE_TOKEN": "not-a-real-token",
        "LOGFIRE_SEND_TO_LOGFIRE": "false",
        "LOGFIRE_CONSOLE": "false",
        "LOGFIRE_CONFIG_DIR": str(ROOT),
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        check=True,
        timeout=60,
    )

    process = subprocess.Popen(
        [sys.executable, ROOT / "src" / "test_utils" / "run_app.py"],
        # Not the repository, where the app would read the developer's .env file.
        cwd=tmp_path_factory.mktemp("app"),
        env=env,
    )
    db = None
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            timeout=30,
            # The app may close an idle connection just as the next request uses it.
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as client:

            async def is_healthy() -> bool:
                if process.poll() is not None:
                    pytest.fail(f"The app stopped with exit code {process.returncode}")
                try:
                    return (await client.get("/status")).status_code == 200
                except httpx.TransportError:
                    return False

            await _wait_for(is_healthy, "the app to report it is healthy", seconds=60)
            db = await asyncpg.connect(_asyncpg_dsn(database))
            yield RunningApp(client, db, stubs)
    finally:
        if db:
            await db.close()
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest_asyncio.fixture(loop_scope="module")
async def managed_group(app: RunningApp) -> AsyncIterator[str]:
    """A group the bot manages, last handled a day ago, with new messages since."""
    group_jid = _new_group_jid()
    await app.db.execute(
        """
        INSERT INTO "group" (group_jid, managed, notify_on_spam, created_at,
                             last_ingest, last_summary_sync)
        VALUES ($1, true, false, now(), now() - interval '1 day', now() - interval '1 day')
        """,
        group_jid,
    )
    for number in range(MESSAGES_FOR_A_SUMMARY):
        await app.receive_message(group_jid, f"Message {number} about databases")
    yield group_jid
    # The endpoints handle every managed group, so leave none for the next test.
    await app.db.execute(
        'UPDATE "group" SET managed = false WHERE group_jid = $1', group_jid
    )


async def test_groups_are_synced(app: RunningApp):
    # The app starts this sync in the background, so it may still be running.
    name = await _wait_for(
        lambda: app.group_value(SYNCED_GROUP_JID, "group_name"),
        "the group sync at startup",
        seconds=20,
    )
    assert name == SYNCED_GROUP_NAME
    assert await app.group_value(SYNCED_GROUP_JID, "owner_jid") == OWNER_JID

    # A group event syncs again and must keep what is stored about the group.
    last_ingest = await app.group_value(SYNCED_GROUP_JID, "last_ingest")
    await app.post(
        "/webhook", {"event": "group.participants", "device_id": "stub", "payload": {}}
    )
    assert await app.group_value(SYNCED_GROUP_JID, "last_ingest") == last_ingest


async def test_first_message_in_a_new_group_is_stored(app: RunningApp):
    group_jid = _new_group_jid()

    await app.receive_message(group_jid, "Hello")

    stored = await app.db.fetch(
        "SELECT text FROM message WHERE group_jid = $1", group_jid
    )
    assert [row["text"] for row in stored] == ["Hello"]


async def test_topic_is_loaded_and_used_in_an_answer(
    app: RunningApp, managed_group: str
):
    last_ingest = await app.group_value(managed_group, "last_ingest")

    await app.post("/load_new_kbtopics")

    topics = await app.db.fetch(
        """
        SELECT subject, summary, count(link.message_id) AS messages
        FROM kbtopic JOIN kb_topic_message AS link ON link.kb_topic_id = kbtopic.id
        WHERE group_jid = $1 GROUP BY kbtopic.id
        """,
        managed_group,
    )
    assert [tuple(topic) for topic in topics] == [
        (TOPIC_SUBJECT, TOPIC_SUMMARY, MESSAGES_FOR_A_SUMMARY)
    ]
    assert await app.group_value(managed_group, "last_ingest") > last_ingest

    await app.receive_message(managed_group, f"@{BOT_NUMBER} which database is best?")

    assert TOPIC_SUMMARY in app.stubs.llm_prompts[-1]
    assert app.sent_to(managed_group) == [LLM_TEXT]


async def test_daily_summary_is_sent_and_recorded(app: RunningApp, managed_group: str):
    last_sync = await app.group_value(managed_group, "last_summary_sync")

    await app.post("/summarize_and_send_to_groups")

    assert app.sent_to(managed_group) == [LLM_TEXT]
    assert await app.group_value(managed_group, "last_summary_sync") > last_sync


async def _wait_for[T](
    check: Callable[[], Awaitable[T | None]], what: str, seconds: int
) -> T:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := await check():
            return result
        await asyncio.sleep(0.05)
    pytest.fail(f"Waited {seconds} seconds for {what}")


def _asyncpg_dsn(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _new_group_jid() -> str:
    return f"{uuid4().int % 10**18:018d}@g.us"
