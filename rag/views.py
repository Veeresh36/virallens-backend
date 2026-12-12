from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from documents.models import DocumentChunk
from .models import ChatMessage, ChatSession
from .services import generate_rag_answer, retrieve_relevant_chunks


def _serialize_message(msg: ChatMessage) -> dict:
    return {
        'id': str(msg.id),
        'role': msg.role,
        'content': msg.content,
        'citations': msg.citations,
        'created_at': msg.created_at.isoformat(),
    }


def _serialize_session(session: ChatSession, include_messages: bool = False) -> dict:
    data = {
        'id': str(session.id),
        'title': session.title,
        'created_at': session.created_at.isoformat(),
        'updated_at': session.updated_at.isoformat(),
    }
    if include_messages:
        data['messages'] = [_serialize_message(m) for m in session.messages.all()]
    return data


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([ScopedRateThrottle])
def chat_list_create_view(request):
    if request.method == 'GET':
        sessions = ChatSession.objects.filter(user=request.user)
        return Response({'sessions': [_serialize_session(s) for s in sessions]})

    request.throttle_scope = 'chat'
    query = (request.data.get('message') or '').strip()
    if not query:
        return Response({'error': 'Message cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)
    if len(query) > 2000:
        return Response({'error': 'Message exceeds 2000 characters.'}, status=status.HTTP_400_BAD_REQUEST)

    session_id = request.data.get('session_id')
    truncate_from_id = request.data.get('truncate_from_message_id')
    if session_id:
        session = get_object_or_404(ChatSession, id=session_id, user=request.user)
        if truncate_from_id:
            target_msg = ChatMessage.objects.filter(id=truncate_from_id, session=session, role=ChatMessage.ROLE_USER).first()
            if target_msg:
                ChatMessage.objects.filter(session=session, created_at__gte=target_msg.created_at).delete()
    else:
        title = query[:60] + ('...' if len(query) > 60 else '')
        session = ChatSession.objects.create(user=request.user, title=title)

    user_msg = ChatMessage.objects.create(session=session, role=ChatMessage.ROLE_USER, content=query)

    try:
        retrieved = retrieve_relevant_chunks(request.user, query)
        answer_text, citations = generate_rag_answer(query, retrieved)
    except RuntimeError as exc:
        return Response({'error': str(exc), 'session_id': str(session.id)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception as exc:
        return Response({'error': f'Failed to generate answer: {exc}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    assistant_msg = ChatMessage.objects.create(
        session=session,
        role=ChatMessage.ROLE_ASSISTANT,
        content=answer_text,
        citations=citations,
    )
    session.save(update_fields=['updated_at'])

    return Response({
        'session': _serialize_session(session),
        'user_message': _serialize_message(user_msg),
        'assistant_message': _serialize_message(assistant_msg),
    })


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def chat_detail_view(request, session_id):
    session = get_object_or_404(ChatSession, id=session_id, user=request.user)
    if request.method == 'GET':
        return Response({'session': _serialize_session(session, include_messages=True)})
    session.delete()
    return Response({'detail': 'Chat session deleted.'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def citation_detail_view(request, chunk_id):
    chunk = get_object_or_404(DocumentChunk, id=chunk_id, user=request.user)
    doc = chunk.version.document
    return Response({
        'citation': {
            'chunk_id': str(chunk.id),
            'document_id': str(doc.id),
            'document_title': doc.title,
            'version_number': chunk.version.version_number,
            'page_number': chunk.page_number,
            'content_type': chunk.content_type,
            'content': chunk.content,
        }
    })
