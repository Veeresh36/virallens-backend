import os
import uuid
import numpy as np
import pdfplumber
from django.conf import settings
from google import genai

from .models import DocumentChunk, DocumentVersion


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Generate normalized embeddings using Gemini's free embedding API."""
    if not settings.GEMINI_API_KEY:
        raise RuntimeError('GEMINI_API_KEY is required for embeddings.')
    client = genai.Client(api_key=settings.GEMINI_API_KEY)
    result = client.models.embed_content(
        model='gemini-embedding-001',
        contents=texts,
    )
    vectors = []
    for emb in result.embeddings:
        vec = np.array(emb.values, dtype=np.float32)
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm
        vectors.append(vec.tolist())
    return vectors


def validate_magic_bytes(file_obj, original_name: str) -> str:
    """
    Validate file content against magic bytes, not just the file extension.
    Returns detected MIME type or raises ValueError.
    """
    ext = os.path.splitext(original_name)[1].lower()
    head = file_obj.read(2048)
    file_obj.seek(0)

    if head.startswith(b'%PDF-'):
        if ext != '.pdf':
            raise ValueError('File signature is PDF, but extension does not match .pdf.')
        return 'application/pdf'

    if ext in ('.txt', '.md'):
        if b'\x00' in head:
            raise ValueError('Binary content detected in a text/markdown file.')
        try:
            head.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError('Text/Markdown file must be valid UTF-8.') from exc
        return 'text/markdown' if ext == '.md' else 'text/plain'

    raise ValueError('Unsupported file type. Only PDF (.pdf), Markdown (.md), and Text (.txt) are allowed.')


def save_private_file(file_obj, user_id: str, ext: str) -> str:
    user_dir = settings.PRIVATE_STORAGE_ROOT / str(user_id)
    user_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4()}{ext}"
    dest = user_dir / safe_name
    with open(dest, 'wb') as out:
        for chunk in file_obj.chunks():
            out.write(chunk)
    return str(dest)


def _format_table_as_markdown(table: list[list[str | None]]) -> str:
    cleaned_rows = []
    for row in table:
        if not row:
            continue
        cells = [(cell or '').replace('\n', ' ').strip() for cell in row]
        if any(cells):
            cleaned_rows.append(cells)
    if not cleaned_rows:
        return ''
    header = cleaned_rows[0]
    lines = [
        '| ' + ' | '.join(header) + ' |',
        '| ' + ' | '.join(['---'] * len(header)) + ' |',
    ]
    for row in cleaned_rows[1:]:
        padded = row + [''] * max(0, len(header) - len(row))
        lines.append('| ' + ' | '.join(padded[:len(header)]) + ' |')
    return '\n'.join(lines)


def _chunk_text(text: str, max_chars: int = 800, overlap: int = 150) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            split_at = text.rfind(' ', start, end)
            if split_at > start + max_chars // 2:
                end = split_at
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return chunks


def extract_and_index_version(version: DocumentVersion) -> None:
    """Parse file (with PDF table extraction), chunk it, embed locally, and store chunks."""
    try:
        raw_items: list[tuple[int | None, str, str]] = []  # (page_number, content_type, content)

        if version.mime_type == 'application/pdf':
            with pdfplumber.open(version.storage_path) as pdf:
                for page_idx, page in enumerate(pdf.pages, start=1):
                    tables = page.extract_tables() or []
                    for tbl in tables:
                        md_tbl = _format_table_as_markdown(tbl)
                        if md_tbl:
                            raw_items.append((page_idx, DocumentChunk.TYPE_TABLE, md_tbl))

                    text = page.extract_text() or ''
                    for piece in _chunk_text(text):
                        raw_items.append((page_idx, DocumentChunk.TYPE_TEXT, piece))
        else:
            with open(version.storage_path, 'r', encoding='utf-8') as f:
                full_text = f.read()
            for piece in _chunk_text(full_text):
                raw_items.append((None, DocumentChunk.TYPE_TEXT, piece))

        if not raw_items and version.mime_type == 'application/pdf' and settings.GEMINI_API_KEY:
            from google import genai
            from google.genai import types
            with open(version.storage_path, 'rb') as f:
                pdf_bytes = f.read()
            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            resp = client.models.generate_content(
                model=settings.GEMINI_MODEL,
                contents=[
                    types.Part.from_bytes(data=pdf_bytes, mime_type='application/pdf'),
                    "Extract ALL text and tables from this scanned PDF verbatim. Format tables as Markdown tables.",
                ],
            )
            ocr_text = (resp.text or '').strip()
            for piece in _chunk_text(ocr_text):
                raw_items.append((1, DocumentChunk.TYPE_TEXT, piece))

        if not raw_items:
            raise ValueError('No readable text or tables found in the uploaded document.')

        texts = [item[2] for item in raw_items]
        vectors = embed_texts(texts)

        chunk_objs = [
            DocumentChunk(
                version=version,
                user=version.document.user,
                chunk_index=idx,
                page_number=page_num,
                content_type=ctype,
                content=content,
                embedding=vec,
            )
            for idx, ((page_num, ctype, content), vec) in enumerate(zip(raw_items, vectors))
        ]
        DocumentChunk.objects.bulk_create(chunk_objs)

        version.status = DocumentVersion.STATUS_READY
        version.save(update_fields=['status'])
    except Exception as exc:
        version.status = DocumentVersion.STATUS_FAILED
        version.error_message = str(exc)
        version.save(update_fields=['status', 'error_message'])
        raise
