import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedTenant, get_authenticated_tenant
from app.db.repositories import TenantRepository, write_audit_log
from app.db.session import get_db
from app.schemas.documents import DocumentCreateRequest, DocumentResponse
from app.services.rag import ingest_document

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def create_document(
    payload: DocumentCreateRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    doc = await ingest_document(
        db,
        tenant_id=auth.tenant.id,
        title=payload.title,
        content=payload.content,
        source_url=payload.source_url,
        metadata=payload.metadata,
    )
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="document.ingested",
        resource_type="document",
        resource_id=str(doc.id),
        trace_id=auth.trace_id,
        payload={"title": doc.title, "chunk_count": doc.chunk_count},
    )
    await db.commit()
    return DocumentResponse(
        id=doc.id,
        tenant_id=doc.tenant_id,
        title=doc.title,
        source_url=doc.source_url,
        status=doc.status,
        chunk_count=doc.chunk_count,
        created_at=doc.created_at,
    )


@router.get("", response_model=list[DocumentResponse])
async def list_documents(
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentResponse]:
    repo = TenantRepository(db, auth.tenant.id)
    docs = await repo.list_documents()
    return [
        DocumentResponse(
            id=d.id,
            tenant_id=d.tenant_id,
            title=d.title,
            source_url=d.source_url,
            status=d.status,
            chunk_count=d.chunk_count,
            created_at=d.created_at,
        )
        for d in docs
    ]


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> None:
    repo = TenantRepository(db, auth.tenant.id)
    deleted = await repo.delete_document(document_id)
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Document not found")
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="document.deleted",
        resource_type="document",
        resource_id=str(document_id),
        trace_id=auth.trace_id,
    )
    await db.commit()
