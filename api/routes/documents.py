import asyncio
import logging
import math
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing.kb_quota import check_knowledge_base_quota
from api.billing.quota import get_user_plan
from api.dependencies import get_admin_or_owner, get_db, get_redis
from api.models.database import AsyncSessionLocal
from api.models.document_chunk import DocumentChunk
from api.models.knowledge_doc import KnowledgeDoc
from api.schemas.chatbot import DocumentResponse
from api.services import pdf_text
from api.services.doc_processor import process_document
from api.services.pdf_text import (
    PdfReaderBusy,
    PdfTooLarge,
    PdfUnreadable,
    extract_pdf_text,
)

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


async def _extract_text(content: bytes, filename: str) -> str:
    if not filename.lower().endswith(".pdf"):
        return content.decode("utf-8", errors="replace")
    try:
        return await extract_pdf_text(content)
    except PdfTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except PdfReaderBusy:
        raise HTTPException(
            status_code=503,
            detail="Other PDFs are being read. Try again shortly.",
            headers={"Retry-After": str(math.ceil(pdf_text.MAX_SECONDS))},
        )
    except PdfUnreadable:
        return ""


async def _process_document_background(doc_id: uuid.UUID) -> None:
    """Run document processing with its own DB session (not request-scoped)."""
    async with AsyncSessionLocal() as session:
        try:
            await process_document(doc_id, session)
        except Exception as e:
            logger.error(
                f"Background doc processing failed for {doc_id}: {e}", exc_info=True
            )
        finally:
            await session.close()


@router.post("/chatbots/{chatbot_id}/documents", response_model=DocumentResponse)
async def upload_document(
    chatbot_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    redis=Depends(get_redis),
    owner: str = Depends(get_admin_or_owner),
):
    # Check knowledge base quota
    plan = await get_user_plan(redis, owner) if "@" in owner else "business"
    quota = await check_knowledge_base_quota(chatbot_id, db, plan)
    if not quota.allowed:
        raise HTTPException(
            status_code=413,
            detail=f"Knowledge base limit reached ({quota.current_bytes // (1024 * 1024)}MB / {quota.limit_bytes // (1024 * 1024)}MB). Upgrade your plan.",
        )

    # The form parser has the size already. The read is bounded in any case.
    content = b""
    too_large = file.size is not None and file.size > MAX_FILE_SIZE
    if not too_large:
        content = await file.read(MAX_FILE_SIZE + 1)
    if too_large or len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File too large (max 10MB)")

    filename = file.filename or ""
    if not (filename.endswith(".pdf") or filename.endswith(".txt")):
        raise HTTPException(status_code=400, detail="Only PDF and TXT files supported")

    await db.commit()  # returns the connection to the pool while the file is read
    text = await _extract_text(content, filename)
    if not text.strip():
        raise HTTPException(status_code=400, detail="Could not extract text from file")

    doc = KnowledgeDoc(
        id=uuid.uuid4(),
        chatbot_id=chatbot_id,
        filename=filename,
        content_text=text,
        status="pending",
        created_at=datetime.now(timezone.utc),
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)

    # Process in background with its own session
    asyncio.create_task(_process_document_background(doc.id))

    return doc


@router.get("/chatbots/{chatbot_id}/documents", response_model=list[DocumentResponse])
async def list_documents(
    chatbot_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_admin_or_owner),
):
    result = await db.execute(
        select(KnowledgeDoc)
        .where(KnowledgeDoc.chatbot_id == chatbot_id)
        .order_by(KnowledgeDoc.created_at.desc())
    )
    return result.scalars().all()


@router.delete("/chatbots/{chatbot_id}/documents/{doc_id}", status_code=204)
async def delete_document(
    chatbot_id: uuid.UUID,
    doc_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_admin_or_owner),
):
    result = await db.execute(
        select(KnowledgeDoc.id).where(
            KnowledgeDoc.id == doc_id,
            KnowledgeDoc.chatbot_id == chatbot_id,
        )
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Document not found")

    await db.execute(
        delete(DocumentChunk).where(
            DocumentChunk.doc_id == doc_id,
            DocumentChunk.chatbot_id == chatbot_id,
        )
    )
    await db.execute(
        delete(KnowledgeDoc).where(
            KnowledgeDoc.id == doc_id,
            KnowledgeDoc.chatbot_id == chatbot_id,
        )
    )
    await db.commit()
