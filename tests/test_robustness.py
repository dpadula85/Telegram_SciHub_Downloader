"""Hang-ups: dead connections, rate limits, early stop, signals (fake client, no network)."""

import asyncio
import os
import signal
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

from doi_paper_downloader import cli, fetcher
from doi_paper_downloader.config import Settings
from doi_paper_downloader.fetcher import process_doi, run_batch, say
from doi_paper_downloader.store import DownloadStore

PDF = SimpleNamespace(
    id=102, message="", out=False, payload=b"%PDF-1.7 body",
    document=SimpleNamespace(mime_type="application/pdf", attributes=[]),
)
TEXT = SimpleNamespace(id=101, message="not found", out=False, document=None)


class ScriptedClient:
    """``send_message`` plays ``script`` in order: an exception class/instance is raised,
    "hang" never returns, "ok" succeeds. Once the script is used up, ``default`` repeats."""

    def __init__(self, script, default="ok", reply=PDF):
        self.script, self.default, self.reply = list(script), default, reply
        self.sent, self.reconnects, self._id = [], 0, 100

    async def send_message(self, entity, text):
        self.sent.append(text)
        step = self.script.pop(0) if self.script else self.default
        if step == "hang":
            await asyncio.Event().wait()
        if step != "ok":
            raise step
        self._id += 1
        return SimpleNamespace(id=self._id)

    async def iter_messages(self, entity, min_id, reverse, limit):
        yield self.reply

    async def download_media(self, msg, file):
        with open(file, "wb") as handle:
            handle.write(msg.payload)
        return file

    async def disconnect(self):
        pass

    async def connect(self):
        self.reconnects += 1

    async def get_entity(self, target):
        return target

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """No real waiting: sleeps return at once, a hang is declared after 0.2 s."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real_sleep(0))
    monkeypatch.setattr(fetcher, "_HANG_MARGIN", 0.2)


def settings_for(tmp_path, **kw):
    kw.setdefault("timeout", 0.1)
    return Settings(api_id=1, api_hash="h", target="@bot", output_dir=tmp_path,
                    session=tmp_path / "s", poll_interval=0.01, pause_between_dois=0,
                    retry_delay=0, **kw)


def run_one(tmp_path, client, doi="10.1000/x", **kw):
    with DownloadStore(tmp_path / "db.sqlite3") as store:
        outcome = asyncio.run(process_doi(client, None, store, doi, settings_for(tmp_path), **kw))
        return outcome, store.status(doi)


def test_hung_connection_is_cut_off_and_retried(tmp_path):
    client = ScriptedClient(["hang"])
    assert run_one(tmp_path, client) == ("downloaded", "downloaded")
    assert len(client.sent) == 2 and client.reconnects == 1


def test_lost_connection_is_retried_after_reconnect(tmp_path):
    client = ScriptedClient([ConnectionError("reset"), ConnectionError("reset")])
    assert run_one(tmp_path, client) == ("downloaded", "downloaded")
    assert len(client.sent) == 3 and client.reconnects == 2


def test_gives_up_after_retries_and_says_so(tmp_path):
    client = ScriptedClient([], default=ConnectionError("down"))
    assert run_one(tmp_path, client) == ("error", "error")
    assert len(client.sent) == 4  # 1 + RETRIES(3)
    with DownloadStore(tmp_path / "db.sqlite3") as store:
        row = store._conn.execute("SELECT message FROM papers").fetchone()[0]
    assert "gave up after 4 attempts" in row


def test_flood_wait_is_retried_for_the_same_doi(tmp_path):
    client = ScriptedClient([FloodWaitError(request=None, capture=0)])
    assert run_one(tmp_path, client) == ("downloaded", "downloaded")
    assert client.sent == ["10.1000/x", "10.1000/x"]
    assert client.reconnects == 0


def test_local_oserror_is_not_retried(tmp_path):
    client = ScriptedClient([], default=PermissionError("disk"))
    assert run_one(tmp_path, client) == ("error", "error")
    assert len(client.sent) == 1


def test_silent_bot_is_a_timeout_and_not_retried(tmp_path):
    client = ScriptedClient([], reply=TEXT)
    assert run_one(tmp_path, client) == ("timeout", "timeout")
    assert len(client.sent) == 1


def test_skip_timeouts_leaves_earlier_timeouts_alone(tmp_path):
    client = ScriptedClient([], reply=TEXT)
    run_one(tmp_path, client)
    client.reply = PDF
    assert run_one(tmp_path, client, skip_timeouts=True) == ("skipped_timeout", "timeout")
    assert len(client.sent) == 1
    assert run_one(tmp_path, client)[0] == "downloaded"  # default: asked again


def batch(tmp_path, client, dois, monkeypatch, **kw):
    monkeypatch.setattr(fetcher, "TelegramClient", lambda *a: client)
    with DownloadStore(tmp_path / "db.sqlite3") as store:
        return asyncio.run(run_batch(settings_for(tmp_path, **kw), dois, store))


def test_batch_stops_after_consecutive_connection_failures(tmp_path, monkeypatch):
    client = ScriptedClient([], default=ConnectionError("down"))
    dois = [f"10.1000/{i}" for i in range(6)]
    out = batch(tmp_path, client, dois, monkeypatch, retries=0, max_failures=3)
    assert out == {"error": 3, "not_tried": 3}
    assert len(client.sent) == 3


def test_batch_keeps_going_through_bot_timeouts(tmp_path, monkeypatch):
    client = ScriptedClient([], reply=TEXT)
    dois = [f"10.1000/{i}" for i in range(4)]
    out = batch(tmp_path, client, dois, monkeypatch, retries=0, max_failures=2)
    assert out == {"timeout": 4}


def test_batch_success_resets_failure_count(tmp_path, monkeypatch):
    client = ScriptedClient([ConnectionError("x"), "ok", ConnectionError("x"), "ok",
                             ConnectionError("x"), "ok"])
    dois = [f"10.1000/{i}" for i in range(6)]
    out = batch(tmp_path, client, dois, monkeypatch, retries=0, max_failures=2)
    assert out == {"error": 3, "downloaded": 3}


def test_batch_can_be_resumed_after_stop(tmp_path, monkeypatch):
    dois = [f"10.1000/{i}" for i in range(4)]
    down = ScriptedClient([], default=ConnectionError("down"))
    assert batch(tmp_path, down, dois, monkeypatch, retries=0, max_failures=2) == {
        "error": 2, "not_tried": 2}
    up = ScriptedClient([])
    assert batch(tmp_path, up, dois, monkeypatch, retries=0) == {"downloaded": 4}


def test_say_survives_a_closed_terminal(monkeypatch):
    def broken_pipe(*args, **kwargs):
        raise BrokenPipeError
    monkeypatch.setattr("builtins.print", broken_pipe)
    say("[OK] still logged")


def test_sigterm_and_sighup_become_keyboard_interrupt():
    previous = cli.install_signal_handlers()
    try:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with pytest.raises(KeyboardInterrupt):
                os.kill(os.getpid(), signum)
    finally:
        cli.restore_signal_handlers(previous)
    assert signal.getsignal(signal.SIGTERM) is not cli._stop_on_signal


def test_sighup_ignored_by_nohup_stays_ignored():
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        previous = cli.install_signal_handlers()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.SIGHUP not in previous
        cli.restore_signal_handlers(previous)
    finally:
        signal.signal(signal.SIGHUP, old)
