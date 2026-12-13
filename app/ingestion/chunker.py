"""Document chunking with recursive text splitting and metadata enrichment."""

import re
from typing import Any, Dict, List, Optional
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.documents import Document as LCDocument

from app.config import get_settings
from app.core.security import sanitize_retrieved_text
from app.ingestion.parsers import ParsedPage

settings = get_settings()

_SECTION_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s+(.+)|(?:Section|Clause|Article|Chapter|Part)\s+[\w.\-]+(?:\s*[:\-–]\s*.+)?)$",
    re.IGNORECASE,
)


def _extract_nearest_section(text_prefix: str, chunk_text: str) -> Optional[str]:
    """Return the most recent section heading preceding or starting the chunk."""
    for source in (chunk_text, text_prefix):
        lines = [ln.strip() for ln in source.splitlines() if ln.strip()]
        candidates = lines[:3] if source is chunk_text else reversed(lines)
        for ln in candidates:
            m = _SECTION_HEADING_RE.match(ln)
            if m:
                heading = (m.group(1) or ln).strip().lstrip("#").strip()
                return heading[:120]
    return None


class DocumentChunker:
    """Chunks parsed document pages into semantically coherent segments."""

    def __init__(self, chunk_size: int = None, chunk_overlap: int = None):
        self.chunk_size = chunk_size or settings.CHUNK_SIZE
        self.chunk_overlap = chunk_overlap or settings.CHUNK_OVERLAP
        self.splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            separators=["\n\n", "\n", ". ", "? ", "! ", " ", ""],
            keep_separator=True,
        )

    def chunk_document(
        self,
        document_id: str,
        filename: str,
        file_type: str,
        pages: List[ParsedPage],
        user_id: Optional[str] = None,
        uploader_username: Optional[str] = None,
        is_persistent: bool = True,
        is_shared: bool = False,
    ) -> List[LCDocument]:
        """Split parsed pages into LangChain Document chunks with complete provenance metadata."""
        chunks: List[LCDocument] = []
        global_index = 0

        for page in pages:
            raw_text = sanitize_retrieved_text(page.text)
            if not raw_text:
                continue

            # Split text of this page
            page_chunks = self.splitter.split_text(raw_text)
            search_cursor = 0

            for split_text in page_chunks:
                clean_chunk = split_text.strip()
                if not clean_chunk:
                    continue

                # Locate chunk offset within page text to compute exact line numbers
                anchor = clean_chunk[: min(80, len(clean_chunk))]
                char_pos = raw_text.find(clean_chunk, max(0, search_cursor - self.chunk_overlap))
                if char_pos == -1:
                    char_pos = raw_text.find(anchor, max(0, search_cursor - self.chunk_overlap))
                if char_pos == -1:
                    char_pos = raw_text.find(anchor)
                if char_pos >= 0:
                    start_line = raw_text[:char_pos].count("\n") + 1
                    end_line = start_line + clean_chunk.count("\n")
                    section = _extract_nearest_section(raw_text[:char_pos], clean_chunk)
                    search_cursor = char_pos + len(clean_chunk)
                else:
                    start_line = 1
                    end_line = 1 + clean_chunk.count("\n")
                    section = _extract_nearest_section("", clean_chunk)

                chunk_id = f"{document_id}_c{global_index}"
                metadata: Dict[str, Any] = {
                    "document_id": document_id,
                    "chunk_id": chunk_id,
                    "filename": filename,
                    "file_type": file_type,
                    "page": page.page_number,
                    "chunk_index": global_index,
                    "start_line": start_line,
                    "end_line": end_line,
                    "source": filename,
                    "user_id": user_id or "anonymous",
                    "uploader_username": uploader_username or "anonymous",
                    "is_persistent": is_persistent,
                    "is_shared": is_shared,
                }
                if section:
                    metadata["section"] = section
                # Include any custom page metadata
                if page.metadata:
                    metadata.update(page.metadata)

                chunks.append(
                    LCDocument(
                        page_content=clean_chunk,
                        metadata=metadata,
                    )
                )
                global_index += 1

        # Populate total chunks count across all chunks
        total = len(chunks)
        for c in chunks:
            c.metadata["total_chunks"] = total

        return chunks
