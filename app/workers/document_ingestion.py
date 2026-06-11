import asyncio
import logging
import uuid
from datetime import datetime, timezone

from qdrant_client import AsyncQdrantClient
from sqlalchemy import select

from app.config import settings
from app.database import async_session_factory
from app.models.document import Document, DocumentStatus
from app.services.chunker import recursive_chunk
from app.services.document_processor import extract_text
from app.services.embedding import embed_texts
from app.services.file_storage import download_document_bytes
from app.services.vector_store import upsert_chunks

logger = logging.getLogger(__name__)


def _get_qdrant_client() -> AsyncQdrantClient:
    if settings.qdrant_url and settings.qdrant_api_key:
        return AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key)
    return AsyncQdrantClient(host=settings.qdrant_host, port=settings.qdrant_port)


async def _run_ingestion(document_id: uuid.UUID) -> None:
    async with async_session_factory() as db:
        result = await db.execute(select(Document).where(Document.id == document_id))
        document = result.scalar_one_or_none()

        if document is None:
            logger.warning("Document %s not found; skipping ingestion.", document_id)
            return

        qdrant: AsyncQdrantClient | None = None
        try:
            if not document.storage_key:
                raise ValueError("Document storage key is missing.")
            if not document.content_type:
                raise ValueError("Document content type is missing.")

            document.status = DocumentStatus.PROCESSING
            document.error_message = None
            await db.commit()

            file_bytes = download_document_bytes(document.storage_key)
            text = extract_text(file_bytes, document.content_type)
            chunks = recursive_chunk(
                text,
                chunk_size=settings.chunk_size,
                chunk_overlap=settings.chunk_overlap,
            )
            if not chunks:
                raise ValueError("No text chunks generated from document.")

            qdrant = _get_qdrant_client()
            total_chunks = 0
            batch_size = 100

            for start in range(0, len(chunks), batch_size):
                chunk_batch = chunks[start : start + batch_size]
                embedding_batch = embed_texts(chunk_batch)
                await upsert_chunks(
                    qdrant,
                    document.organization_id,
                    document.id,
                    document.knowledge_base_id,
                    chunk_batch,
                    embedding_batch,
                    document.filename,
                    chunk_index_offset=start,
                )
                total_chunks += len(chunk_batch)

            document.status = DocumentStatus.READY
            document.chunk_count = total_chunks
            document.processed_at = datetime.now(timezone.utc)
            await db.commit()
            logger.info("Document %s processed: %d chunks", document_id, total_chunks)

        except Exception as exc:
            logger.exception("Document ingestion failed: %s", document_id)
            document.status = DocumentStatus.FAILED
            document.error_message = str(exc)[:1000] or "Processing failed."
            await db.commit()
        finally:
            if qdrant is not None:
                await qdrant.close()


def ingest_document(document_id: str) -> None:
    asyncio.run(_run_ingestion(uuid.UUID(document_id)))
