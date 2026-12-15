"""fetcher.py - send DOIs to a Telegram bot/chat and collect the returned PDFs.

Telegram is used through a *user account* (Telethon), not a bot token: the
first run asks interactively for the phone number, login code and, if
enabled, the 2FA password, and stores the login in a ``.session`` file.

For each DOI the DOI is sent as a plain message; only messages newer than
that request are inspected, so an old attachment cannot be mistaken for the
current answer. A document is accepted only if it is a PDF by MIME type or
file name *and* starts with the ``%PDF-`` signature. One DOI is handled at a
time, so replies from a bot that answers asynchronously cannot be mixed up.

Long unattended batches: every attempt has a hard deadline (``timeout`` plus
``_HANG_MARGIN``), so a connection that died without an error cannot block the
run. A lost connection or a rate limit is retried for the same DOI after a
reconnect, waiting ``retry_delay`` s, then 3x longer each time. The batch stops
by itself after ``max_failures`` DOIs in a row failed for such a reason (a bot
that merely does not know a paper does not count), and can be resumed.
"""

import asyncio
import logging
import time
from collections import Counter
from pathlib import Path
from typing import Dict, Optional, Sequence, Set, Union

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError

from .config import Settings
from .dois import safe_filename
from .store import DownloadStore

log = logging.getLogger(__name__)

PDF_SIGNATURE = b"%PDF-"
#: Seconds added to ``timeout`` before an attempt is declared hung.
_HANG_MARGIN = 60.0
#: Seconds allowed for disconnecting or reconnecting the client.
_CONNECT_TIMEOUT = 60.0
#: Failures of the connection itself (retried), as opposed to other OSErrors
#: such as a full disk (not retried).
_TRANSIENT = (asyncio.TimeoutError, TimeoutError, ConnectionError)
#: Messages fetched per poll; the answer to one DOI is a handful at most.
_POLL_LIMIT = 100


def say(text: str) -> None:
    """Print a progress line (flushed, for ``nohup``/``tail``) and keep it in the log.

    A closed terminal (SIGHUP, broken pipe) must not kill the batch, so a
    failing ``print`` is ignored: the line is in the log file anyway.
    """
    log.info(text.strip())
    try:
        print(text, flush=True)
    except OSError:
        pass


def is_pdf_document(msg) -> bool:
    """True if ``msg`` carries a document that is a PDF by MIME type or file name."""
    document = getattr(msg, "document", None)
    if document is None:
        return False
    if (document.mime_type or "").lower() == "application/pdf":
        return True
    names = [
        getattr(attr, "file_name", None) for attr in document.attributes or []
    ]
    return any(name.lower().endswith(".pdf") for name in names if name)


async def _download_pdf(client: TelegramClient, msg, destination: Path) -> bool:
    """Download ``msg`` next to ``destination`` and move it into place if it is a PDF."""
    temp = destination.with_name(f".{destination.name}.download")
    downloaded: Optional[Path] = None
    try:
        result = await client.download_media(msg, file=str(temp))
        if not result:
            return False
        downloaded = Path(result)
        with downloaded.open("rb") as handle:
            signature = handle.read(len(PDF_SIGNATURE))
        if signature != PDF_SIGNATURE:
            log.warning("message %d: document is not a PDF (bad signature)", msg.id)
            return False
        downloaded.replace(destination)
        return True
    finally:
        temp.unlink(missing_ok=True)
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)


async def wait_for_pdf(
    client: TelegramClient,
    entity,
    after_message_id: int,
    destination: Path,
    timeout: float,
    poll_interval: float,
) -> Optional[Path]:
    """Poll messages newer than ``after_message_id`` until a valid PDF arrives.

    Returns ``destination`` on success and None after ``timeout`` seconds.
    Every message is examined once; a rejected one is not downloaded again.
    """
    deadline = time.monotonic() + timeout
    seen: Set[int] = set()

    while time.monotonic() < deadline:
        try:
            async for msg in client.iter_messages(
                entity, min_id=after_message_id, reverse=True, limit=_POLL_LIMIT
            ):
                if msg.out or msg.id in seen:
                    continue
                seen.add(msg.id)
                if not is_pdf_document(msg):
                    log.debug("reply without PDF: %r", (msg.message or "")[:200])
                    continue
                if await _download_pdf(client, msg, destination):
                    return destination
        except FloodWaitError as exc:
            log.warning("rate limited while polling: waiting %d s", exc.seconds)
            await asyncio.sleep(exc.seconds + 1)
        await asyncio.sleep(poll_interval)

    return None


async def _request_pdf(client: TelegramClient, entity, doi: str,
                       destination: Path, settings: Settings) -> Optional[Path]:
    """Send ``doi`` and wait for the PDF; None if none arrives within the timeout."""
    sent = await client.send_message(entity, doi)
    return await wait_for_pdf(
        client, entity, sent.id, destination,
        timeout=settings.timeout, poll_interval=settings.poll_interval,
    )


async def _reconnect(client: TelegramClient) -> None:
    """Drop and re-open the connection; a failure is logged and left to the next attempt."""
    try:
        await asyncio.wait_for(client.disconnect(), _CONNECT_TIMEOUT)
        await asyncio.wait_for(client.connect(), _CONNECT_TIMEOUT)
    except (*_TRANSIENT, RPCError) as exc:
        log.warning("reconnect failed: %s: %s", type(exc).__name__, exc)


async def process_doi(
    client: TelegramClient,
    entity,
    store: DownloadStore,
    doi: str,
    settings: Settings,
    force: bool = False,
    skip_timeouts: bool = False,
) -> str:
    """Request one DOI and record the outcome. Returns the status string.

    ``skip_timeouts`` leaves alone a DOI whose last request timed out (the bot
    most likely does not have the paper); the status is then ``skipped_timeout``.
    """
    destination = settings.output_dir / f"{safe_filename(doi)}.pdf"
    previous = store.status(doi)

    if not force and previous == "downloaded" and destination.exists():
        say(f"[SKIP] {doi} (already downloaded)")
        return "skipped"
    if not force and skip_timeouts and previous == "timeout":
        say(f"[SKIP] {doi} (timed out in an earlier run)")
        return "skipped_timeout"

    say(f"[SEND] {doi}")
    store.record(doi, "pending", message="DOI sent; waiting for PDF")

    attempts = settings.retries + 1
    status, message = "error", ""
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            say(f"[RETRY] {doi} (attempt {attempt}/{attempts})")
        try:
            path = await asyncio.wait_for(
                _request_pdf(client, entity, doi, destination, settings),
                timeout=settings.timeout + _HANG_MARGIN,
            )
        except FloodWaitError as exc:
            status, message = "rate_limited", f"Telegram rate limit: wait {exc.seconds}s"
            say(f"[WAIT] {doi}: {message}")
            await asyncio.sleep(exc.seconds + 1)
            continue
        except _TRANSIENT as exc:
            status = "error"
            message = (f"connection lost or no answer from Telegram "
                       f"({type(exc).__name__}: {exc})")
            say(f"[ERR]  {doi}: {message}")
            await asyncio.sleep(settings.retry_delay * 3 ** (attempt - 1))
            await _reconnect(client)
            continue
        except (RPCError, OSError) as exc:
            message = f"{type(exc).__name__}: {exc}"
            say(f"[ERR]  {doi}: {message}")
            store.record(doi, "error", message=message)
            return "error"

        if path is None:
            message = f"No PDF within {settings.timeout:g}s"
            say(f"[TIME] {doi} ({message})")
            store.record(doi, "timeout", message=message)
            return "timeout"

        say(f"[OK]   {doi} -> {path}")
        store.record(doi, "downloaded", str(path), "PDF received and validated")
        return "downloaded"

    store.record(doi, status, message=f"{message} (gave up after {attempts} attempts)")
    return status


def _target_entity(target: str) -> Union[int, str]:
    """Numeric chat IDs must be passed to Telethon as int, usernames as str."""
    return int(target) if target.lstrip("-").isdigit() else target


def _protect_session(session: Path) -> None:
    """Make the login file readable by the owner only: it grants account access."""
    path = session.with_name(session.name + ".session")
    try:
        path.chmod(0o600)
    except OSError as exc:
        log.warning("could not restrict permissions on %s: %s", path, exc)


async def run_batch(
    settings: Settings,
    dois: Sequence[str],
    store: DownloadStore,
    force: bool = False,
    skip_timeouts: bool = False,
) -> Dict[str, int]:
    """Process ``dois`` in order; returns the number of DOIs per outcome.

    After ``settings.max_failures`` DOIs in a row ended as ``error`` or
    ``rate_limited`` (the connection or the account, not the bot's answer) the
    batch stops and the rest is reported as ``not_tried``.
    """
    outcomes: Counter = Counter()
    failures_in_a_row = 0
    client = TelegramClient(str(settings.session), settings.api_id, settings.api_hash)
    # Entering the context manager starts the client (interactive login on first run).
    async with client:
        _protect_session(settings.session)
        try:
            entity = await client.get_entity(_target_entity(settings.target))
        except ValueError as exc:
            raise ValueError(
                f"cannot resolve TG_TARGET {settings.target!r}: {exc}. Open the "
                "bot or chat once in the Telegram app and check the spelling."
            ) from exc
        say(f"Telegram connected. Target: {settings.target}")
        say(f"DOIs queued: {len(dois)}")
        for index, doi in enumerate(dois, start=1):
            say(f"\n[{index}/{len(dois)}]")
            outcome = await process_doi(
                client, entity, store, doi, settings, force, skip_timeouts)
            outcomes[outcome] += 1
            if outcome in ("error", "rate_limited"):
                failures_in_a_row += 1
            elif outcome in ("downloaded", "timeout"):
                failures_in_a_row = 0
            if settings.max_failures and failures_in_a_row >= settings.max_failures:
                remaining = len(dois) - index
                if remaining:
                    outcomes["not_tried"] += remaining
                say(f"\nStopping: {failures_in_a_row} DOIs in a row failed on "
                    f"{outcome!r}, so Telegram or the account is probably the "
                    f"problem. {remaining} DOIs not tried. Fix it and run "
                    "the same command again to resume.")
                break
            if index < len(dois):
                await asyncio.sleep(settings.pause_between_dois)
    return dict(outcomes)
