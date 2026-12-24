"""Reads PDF text in a separate process, with limits on what one file can use."""

import asyncio
import logging
import math
import os
import sys
from pathlib import Path

from api.services.pdf_worker import TOO_LARGE

logger = logging.getLogger(__name__)

MAX_PAGES = 500
MAX_CHARACTERS = 2_000_000
MAX_SECONDS: float = 15
MAX_MEMORY_BYTES = 512 * 1024 * 1024  # not applied on macOS
MAX_AT_ONCE = 2

_WORKER = str(Path(__file__).with_name("pdf_worker.py"))
_running = 0


class PdfTooLarge(Exception):
    def __init__(self) -> None:
        super().__init__(
            f"PDF is too large to read (max {MAX_PAGES} pages, "
            f"{MAX_CHARACTERS:,} characters and {MAX_SECONDS} seconds)"
        )


class PdfUnreadable(Exception):
    pass


class PdfReaderBusy(Exception):
    pass


async def extract_pdf_text(content: bytes) -> str:
    """The text of every page. Refuses at once if MAX_AT_ONCE are being read."""
    global _running
    if _running >= MAX_AT_ONCE:
        raise PdfReaderBusy
    _running += 1
    try:
        return await _run_worker(content)
    finally:
        _running -= 1


def _worker_environment() -> dict[str, str]:
    """What Python needs to start, and none of the API's settings."""
    names = ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT")
    return {name: os.environ[name] for name in names if name in os.environ}


async def _run_worker(content: bytes) -> str:
    limits = (MAX_PAGES, MAX_CHARACTERS, math.ceil(MAX_SECONDS), MAX_MEMORY_BYTES)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        _WORKER,
        *map(str, limits),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_worker_environment(),
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(content), MAX_SECONDS)
    except TimeoutError:
        raise PdfTooLarge from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode == TOO_LARGE:
        raise PdfTooLarge
    if process.returncode != 0:
        logger.info("PDF worker ended with code %s", process.returncode)
        raise PdfUnreadable
    return output.decode("utf-8")
