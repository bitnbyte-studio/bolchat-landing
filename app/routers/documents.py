import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, UploadFile, status
from sqlalchemy import select

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import CurrentUserDep, DatabaseDep, QdrantDep
from app.models.document import Document, DocumentStatus
from app.models.knowledge_base import KnowledgeBase
from app.schemas.document import DocumentResponse, UploadResponse
from app.services.document_processor import ALLOWED_CONTENT_TYPES
from app.services.file_storage import (
    delete_document_object,
    document_object_key,
    upload_document_bytes,
)
from app.services.ingestion_queue import enqueue_document_ingestion
from app.services.vector_store import delete_document_chunks

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])


@router.post("/upload", status_code=202)
@limiter.limit("10/hour")
async def upload_document(
    request: Request,
    file: UploadFile,
    organization: CurrentUserDep,
    db: DatabaseDep,
    kb_id: Annotated[uuid.UUID, Query(alias="kbId")]
) -> UploadResponse:
    # 1. Verify Knowledge Base belongs to Organization
    kb_result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, 
            KnowledgeBase.organization_id == organization.organization_id
        )
    )
    if not kb_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Knowledge base not found or access denied")

    content_type = file.content_type or ""
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {content_type}. Allowed: {list(ALLOWED_CONTENT_TYPES.keys())}",
        )

    file_bytes = await file.read()
    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    if len(file_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds {settings.max_upload_size_mb}MB limit.",
        )

    doc_id = uuid.uuid4()
    filename = file.filename or "untitled"
    storage_key = document_object_key(organization.organization_id, doc_id, filename)
    try:
        upload_document_bytes(storage_key, file_bytes, content_type)
    except Exception as exc:
        logger.exception("Failed to upload document to S3")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document storage is temporarily unavailable. Please try again shortly.",
        ) from exc

    document = Document(
        id=doc_id,
        organization_id=organization.organization_id,
        knowledge_base_id=kb_id,
        filename=filename,
        file_type=ALLOWED_CONTENT_TYPES[content_type],
        content_type=content_type,
        storage_key=storage_key,
        status=DocumentStatus.PROCESSING,
    )
    db.add(document)
    await db.commit()
    await db.refresh(document)

    try:
        enqueue_document_ingestion(str(document.id))
    except Exception as exc:
        logger.exception("Failed to enqueue document ingestion job")
        document.status = DocumentStatus.FAILED
        document.error_message = "Document was stored but processing could not be queued."
        await db.commit()

    return UploadResponse(
        document=DocumentResponse(
            id=document.id,
            filename=document.filename,
            file_type=document.file_type,
            status=document.status,
            chunk_count=document.chunk_count,
            error_message=document.error_message,
            created_at=document.created_at,
        )
    )


@router.get("")
@limiter.limit("60/minute")
async def list_documents(
    request: Request,
    organization: CurrentUserDep,
    db: DatabaseDep,
    kb_id: Annotated[uuid.UUID | None, Query(alias="kbId")] = None
):
    query = select(Document).where(Document.organization_id == organization.organization_id)
    if kb_id:
        query = query.where(Document.knowledge_base_id == kb_id)
        
    result = await db.execute(query.order_by(Document.created_at.desc()))
    docs = result.scalars().all()
    data = [
        DocumentResponse(
            id=d.id,
            filename=d.filename,
            file_type=d.file_type,
            status=d.status,
            chunk_count=d.chunk_count,
            error_message=d.error_message,
            created_at=d.created_at,
        )
        for d in docs
    ]
    return {"success": True, "data": data}


@router.delete("/{document_id}", status_code=204)
async def delete_document(
    document_id: uuid.UUID,
    organization: CurrentUserDep,
    db: DatabaseDep,
    qdrant: QdrantDep,
) -> None:
    result = await db.execute(
        select(Document).where(Document.id == document_id, Document.organization_id == organization.organization_id)
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    try:
        await delete_document_chunks(qdrant, organization.organization_id, document_id)
    except Exception as e:
        logger.warning("Failed to delete chunks from Qdrant for doc %s: %s", document_id, e)
    if doc.storage_key:
        try:
            delete_document_object(doc.storage_key)
        except Exception as e:
            logger.warning("Failed to delete S3 object for doc %s: %s", document_id, e)
    await db.delete(doc)
    await db.commit()
