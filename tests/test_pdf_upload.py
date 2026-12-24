"""Reading an uploaded PDF is bounded and does not stop other requests."""

import asyncio
import time
import uuid
from unittest.mock import MagicMock, patch

import fitz
import pytest

SLOW_PAGES = 60


def _pdf(pages=1, line="Opening hours are 9 to 5.") -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page().insert_text((72, 72), line)
    return doc.tobytes()


def _slow_pdf(pages=SLOW_PAGES) -> bytes:
    """Small file, slow to read: every page shares one long content stream."""
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "x")
    content = doc[0].get_contents()[0]
    line = b"BT /helv 1 Tf 72 72 Td (" + b"a" * 60 + b") Tj ET\n"
    doc.update_stream(content, line * 700)
    for _ in range(pages - 1):
        doc.fullcopy_page(0)
    return doc.tobytes(garbage=4, deflate=True)


@pytest.fixture
def upload(client, admin_headers, chatbot_id, mock_db):
    mock_db.add = MagicMock()

    async def refresh(doc):
        doc.chunk_count = 0

    mock_db.refresh.side_effect = refresh

    async def send(content, name="file.pdf"):
        with patch(
            "api.routes.documents._process_document_background", MagicMock()
        ), patch("api.routes.documents.asyncio.create_task"):
            return await client.post(
                f"/api/v1/chatbots/{chatbot_id}/documents",
                files={"file": (name, content, "application/pdf")},
                headers=admin_headers,
            )

    return send


def _saved_text(mock_db):
    return mock_db.add.call_args.args[0].content_text


async def test_a_pdf_is_read(upload, mock_db):
    reply = await upload(_pdf(pages=2, line="Café opens at 9."))
    assert reply.status_code == 200
    assert _saved_text(mock_db).count("Café opens at 9.") == 2


async def test_other_work_continues_while_a_pdf_is_read(upload):
    content = _slow_pdf()
    assert len(content) < 100_000
    gaps = []

    async def tick():
        while True:
            start = time.perf_counter()
            await asyncio.sleep(0.01)
            gaps.append(time.perf_counter() - start)

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0.05)
    await upload(content)
    await asyncio.sleep(0.02)
    ticker.cancel()
    assert max(gaps) < 0.5


@pytest.mark.parametrize("content", [b"not a pdf", b"%PDF-1.7\n%%EOF", b""])
async def test_an_unreadable_pdf_is_refused(upload, mock_db, content):
    reply = await upload(content)
    assert reply.status_code == 400
    mock_db.add.assert_not_called()


async def test_a_locked_pdf_is_refused(upload):
    doc = fitz.open(stream=_pdf())
    locked = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256, user_pw=uuid.uuid4().hex, owner_pw="o"
    )
    assert (await upload(locked)).status_code == 400


async def test_too_many_pages_are_refused(upload, monkeypatch, mock_db):
    monkeypatch.setattr("api.services.pdf_text.MAX_PAGES", 2)
    assert (await upload(_pdf(pages=2))).status_code == 200
    mock_db.add.reset_mock()
    reply = await upload(_pdf(pages=3))
    assert reply.status_code == 413
    assert "2 pages" in reply.json()["detail"]
    mock_db.add.assert_not_called()


async def test_too_much_text_is_refused(upload, monkeypatch, mock_db):
    monkeypatch.setattr("api.services.pdf_text.MAX_CHARACTERS", 100)
    reply = await upload(_pdf(pages=5))
    assert reply.status_code == 413
    mock_db.add.assert_not_called()


async def test_a_slow_pdf_is_stopped(upload, monkeypatch, mock_db):
    from api.services import pdf_text

    processes = []
    start_process = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        processes.append(await start_process(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(pdf_text, "MAX_SECONDS", 0.3)
    monkeypatch.setattr(pdf_text.asyncio, "create_subprocess_exec", record)
    start = time.perf_counter()
    reply = await upload(_slow_pdf(pages=400))
    assert time.perf_counter() - start < 3
    assert reply.status_code == 413
    assert len(processes) == 1 and processes[0].returncode is not None
    mock_db.add.assert_not_called()
    monkeypatch.undo()
    assert (await upload(_pdf())).status_code == 200  # its slot is free again


async def test_pdfs_read_at_once_are_limited(upload, monkeypatch):
    from api.services import pdf_text

    monkeypatch.setattr(pdf_text, "MAX_SECONDS", 1)
    slow = _slow_pdf(pages=400)
    replies = await asyncio.gather(
        *(upload(slow) for _ in range(pdf_text.MAX_AT_ONCE + 1))
    )
    codes = sorted(reply.status_code for reply in replies)
    assert codes == [413] * pdf_text.MAX_AT_ONCE + [503]


async def test_no_transaction_is_open_while_a_pdf_is_read(upload, mock_db):
    async def read(content):
        assert mock_db.commit.await_count == 1
        return "text"

    with patch("api.routes.documents.extract_pdf_text", read):
        assert (await upload(_pdf())).status_code == 200
    assert mock_db.commit.await_count == 2
