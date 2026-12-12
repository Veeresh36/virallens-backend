import os
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes, throttle_classes
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from .models import Document, DocumentVersion
from .services import extract_and_index_version, save_private_file, validate_magic_bytes


def _serialize_version(v: DocumentVersion) -> dict:
    return {
        'id': str(v.id),
        'version_number': v.version_number,
        'file_name': v.file_name,
        'mime_type': v.mime_type,
        'file_size': v.file_size,
        'status': v.status,
        'error_message': v.error_message,
        'chunk_count': v.chunks.count(),
        'created_at': v.created_at.isoformat(),
    }


def _serialize_document(doc: Document) -> dict:
    return {
        'id': str(doc.id),
        'title': doc.title,
        'active_version': _serialize_version(doc.active_version) if doc.active_version else None,
        'version_count': doc.versions.count(),
        'created_at': doc.created_at.isoformat(),
        'updated_at': doc.updated_at.isoformat(),
    }


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser])
@throttle_classes([ScopedRateThrottle])
def document_list_create_view(request):
    if request.method == 'GET':
        docs = Document.objects.filter(user=request.user).select_related('active_version')
        return Response({'documents': [_serialize_document(d) for d in docs]})

    request.throttle_scope = 'upload'
    uploaded = request.FILES.get('file')
    if not uploaded:
        return Response({'error': 'No file provided.'}, status=status.HTTP_400_BAD_REQUEST)

    if uploaded.size > settings.MAX_UPLOAD_SIZE_BYTES:
        return Response({'error': 'File exceeds the 20 MB limit.'}, status=status.HTTP_400_BAD_REQUEST)

    title = (request.data.get('title') or uploaded.name).strip()[:255]
    if not title:
        return Response({'error': 'Document title is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        mime_type = validate_magic_bytes(uploaded, uploaded.name)
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    ext = os.path.splitext(uploaded.name)[1].lower()
    storage_path = save_private_file(uploaded, str(request.user.id), ext)

    with transaction.atomic():
        doc = Document.objects.create(user=request.user, title=title)
        version = DocumentVersion.objects.create(
            document=doc,
            version_number=1,
            file_name=uploaded.name[:255],
            mime_type=mime_type,
            file_size=uploaded.size,
            storage_path=storage_path,
        )
        doc.active_version = version
        doc.save(update_fields=['active_version'])

    try:
        extract_and_index_version(version)
    except Exception as exc:
        return Response(
            {'error': f'Document uploaded but indexing failed: {exc}', 'document': _serialize_document(doc)},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    doc.refresh_from_db()
    return Response({'document': _serialize_document(doc)}, status=status.HTTP_201_CREATED)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def document_detail_view(request, doc_id):
    doc = get_object_or_404(Document, id=doc_id, user=request.user)

    if request.method == 'GET':
        return Response({'document': _serialize_document(doc)})

    # Permanent deletion: remove physical files, DB rows (cascade chunks/embeddings), and scrub citations
    versions = list(doc.versions.all())
    doc_id_str = str(doc.id)

    with transaction.atomic():
        # Scrub citations in user's chat messages referencing this document
        from rag.models import ChatMessage
        for msg in ChatMessage.objects.filter(session__user=request.user).exclude(citations=[]):
            filtered = [c for c in msg.citations if c.get('document_id') != doc_id_str]
            if len(filtered) != len(msg.citations):
                msg.citations = filtered
                msg.save(update_fields=['citations'])

        doc.delete()

    for v in versions:
        v.delete_stored_file()

    return Response({'detail': 'Document, versions, chunks, embeddings, and citations permanently deleted.'})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser])
@throttle_classes([ScopedRateThrottle])
def document_versions_view(request, doc_id):
    doc = get_object_or_404(Document, id=doc_id, user=request.user)

    if request.method == 'GET':
        versions = doc.versions.all()
        return Response({'versions': [_serialize_version(v) for v in versions]})

    request.throttle_scope = 'upload'
    uploaded = request.FILES.get('file')
    if not uploaded:
        return Response({'error': 'No file provided.'}, status=status.HTTP_400_BAD_REQUEST)

    if uploaded.size > settings.MAX_UPLOAD_SIZE_BYTES:
        return Response({'error': 'File exceeds the 20 MB limit.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        mime_type = validate_magic_bytes(uploaded, uploaded.name)
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    ext = os.path.splitext(uploaded.name)[1].lower()
    storage_path = save_private_file(uploaded, str(request.user.id), ext)

    with transaction.atomic():
        max_ver = doc.versions.aggregate(m=Max('version_number'))['m'] or 0
        version = DocumentVersion.objects.create(
            document=doc,
            version_number=max_ver + 1,
            file_name=uploaded.name[:255],
            mime_type=mime_type,
            file_size=uploaded.size,
            storage_path=storage_path,
        )
        doc.active_version = version
        doc.save(update_fields=['active_version', 'updated_at'])

    try:
        extract_and_index_version(version)
    except Exception as exc:
        return Response(
            {'error': f'Version uploaded but indexing failed: {exc}'},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    return Response({'version': _serialize_version(version)}, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def activate_version_view(request, doc_id, version_id):
    doc = get_object_or_404(Document, id=doc_id, user=request.user)
    version = get_object_or_404(DocumentVersion, id=version_id, document=doc)
    if version.status != DocumentVersion.STATUS_READY:
        return Response({'error': 'Cannot activate a version that is not ready.'}, status=status.HTTP_400_BAD_REQUEST)
    doc.active_version = version
    doc.save(update_fields=['active_version', 'updated_at'])
    return Response({'document': _serialize_document(doc)})
