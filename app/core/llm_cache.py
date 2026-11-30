"""Bounded LRU+TTL caches for LLM responses and query embeddings, plus VPS concurrency bulkhead."""

import asyncio
import hashlib
import sys
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple


@dataclass
class CachedLLMResponse:
    """Cached final response payload for an identical normalized query and document scope."""

    cache_key: str
    answer: str
    citations: List[Dict[str, Any]]
    response_type: str
    intent: str
    semantic_intent: Optional[str] = None
    semantic_intent_label: Optional[str] = None
    meaning_query: Optional[str] = None
    generation_grounded: bool = True
    room_id: Optional[str] = None
    document_ids: Tuple[str, ...] = field(default_factory=tuple)
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0

    def approximate_bytes(self) -> int:
        size = sys.getsizeof(self) + sys.getsizeof(self.answer) + sys.getsizeof(self.cache_key)
        for c in self.citations:
            size += sys.getsizeof(c) + sys.getsizeof(str(c.get("excerpt", "")))
        return size

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at <= 0:
            return False
        return (now or time.time()) > self.expires_at


class LLMResponseCache:
    """Thread/async-safe bounded LRU+TTL cache for LLM responses with room & document invalidation."""

    def __init__(
        self,
        max_items: int = 512,
        max_bytes: int = 8 * 1024 * 1024,
        ttl_seconds: int = 1800,
    ):
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, CachedLLMResponse] = OrderedDict()
        self._total_bytes: int = 0
        self.hits: int = 0
        self.misses: int = 0

    @staticmethod
    def make_key(
        query: str,
        room_id: Optional[str],
        document_ids: Optional[List[str]],
        provider: str,
        model: str,
        top_k: int = 4,
    ) -> str:
        norm_q = " ".join((query or "").lower().strip().split())
        docs_part = ",".join(sorted(document_ids)) if document_ids else "none"
        raw = f"{room_id or 'global'}|{docs_part}|{provider}|{model}|{top_k}|{norm_q}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, cache_key: str) -> Optional[CachedLLMResponse]:
        entry = self._entries.get(cache_key)
        if entry is None:
            self.misses += 1
            return None
        if entry.is_expired():
            self._evict_key(cache_key)
            self.misses += 1
            return None
        self._entries.move_to_end(cache_key)
        self.hits += 1
        return entry

    def put(self, entry: CachedLLMResponse) -> None:
        if entry.expires_at <= 0 and self.ttl_seconds > 0:
            entry.expires_at = time.time() + self.ttl_seconds
        if entry.cache_key in self._entries:
            self._evict_key(entry.cache_key)

        entry_bytes = entry.approximate_bytes()
        while (
            len(self._entries) >= self.max_items
            or (self._total_bytes + entry_bytes) > self.max_bytes
        ) and self._entries:
            oldest_key, _ = self._entries.popitem(last=False)
            # Approximate reclaim when evicting oldest
            self._total_bytes = max(0, self._total_bytes - 512)

        self._entries[entry.cache_key] = entry
        self._total_bytes += entry_bytes

    def _evict_key(self, cache_key: str) -> None:
        entry = self._entries.pop(cache_key, None)
        if entry is not None:
            self._total_bytes = max(0, self._total_bytes - entry.approximate_bytes())

    def invalidate_document(self, document_id: str) -> int:
        """Invalidate all cached answers that depended on a specific document_id."""
        if not document_id:
            return 0
        to_remove = [
            k for k, v in self._entries.items() if document_id in v.document_ids
        ]
        for k in to_remove:
            self._evict_key(k)
        return len(to_remove)

    def invalidate_room(self, room_id: str) -> int:
        """Invalidate all cached answers scoped to a specific room."""
        if not room_id:
            return 0
        to_remove = [k for k, v in self._entries.items() if v.room_id == room_id]
        for k in to_remove:
            self._evict_key(k)
        return len(to_remove)

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0

    def get_stats(self) -> Dict[str, Any]:
        return {
            "items": len(self._entries),
            "max_items": self.max_items,
            "total_bytes": self._total_bytes,
            "max_bytes": self.max_bytes,
            "hits": self.hits,
            "misses": self.misses,
        }


@dataclass
class _EmbeddingEntry:
    vector: List[float]
    expires_at: float


class EmbeddingCache:
    """Bounded LRU+TTL cache for query embedding vectors to avoid redundant Ollama /api/embed calls."""

    def __init__(self, max_items: int = 1024, ttl_seconds: int = 3600):
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, _EmbeddingEntry] = OrderedDict()
        self.hits: int = 0
        self.misses: int = 0

    @staticmethod
    def make_key(provider: str, model: str, text: str) -> str:
        norm = " ".join((text or "").strip().split())
        raw = f"{provider}|{model}|{norm}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, provider: str, model: str, text: str) -> Optional[List[float]]:
        key = self.make_key(provider, model, text)
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        if entry.expires_at > 0 and time.time() > entry.expires_at:
            self._entries.pop(key, None)
            self.misses += 1
            return None
        self._entries.move_to_end(key)
        self.hits += 1
        return entry.vector

    def put(self, provider: str, model: str, text: str, vector: List[float]) -> None:
        key = self.make_key(provider, model, text)
        if key in self._entries:
            self._entries.pop(key, None)
        while len(self._entries) >= self.max_items and self._entries:
            self._entries.popitem(last=False)
        exp = time.time() + self.ttl_seconds if self.ttl_seconds > 0 else 0.0
        self._entries[key] = _EmbeddingEntry(vector=vector, expires_at=exp)

    def clear(self) -> None:
        self._entries.clear()

    def get_stats(self) -> Dict[str, Any]:
        return {
            "items": len(self._entries),
            "max_items": self.max_items,
            "hits": self.hits,
            "misses": self.misses,
        }


class LLMConcurrencyLimiter:
    """Bulkhead semaphore protecting local VPS inference from concurrent overload."""

    def __init__(self, max_concurrent: int = 2, wait_timeout: float = 15.0):
        self.max_concurrent = max(1, int(max_concurrent))
        self.wait_timeout = max(0.05, float(wait_timeout))
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.active_count: int = 0
        self.waiting_count: int = 0
        self.rejected_count: int = 0

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop:
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
            self._loop = loop
        return self._semaphore

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        sem = self._get_semaphore()
        # Reject immediately if queue depth is already saturated (> 2x max_concurrent waiting)
        if self.waiting_count >= self.max_concurrent * 2:
            self.rejected_count += 1
            raise TimeoutError("Local LLM inference queue is currently full. Please retry shortly.")

        self.waiting_count += 1
        try:
            await asyncio.wait_for(sem.acquire(), timeout=self.wait_timeout)
        except asyncio.TimeoutError:
            self.rejected_count += 1
            raise TimeoutError(
                f"Local LLM inference timed out waiting for an available slot ({self.wait_timeout:.0f}s)."
            )
        finally:
            self.waiting_count = max(0, self.waiting_count - 1)

        self.active_count += 1
        try:
            yield
        finally:
            self.active_count = max(0, self.active_count - 1)
            sem.release()


def create_default_caches() -> Tuple[LLMResponseCache, EmbeddingCache, LLMConcurrencyLimiter]:
    """Instantiate caches and limiter from application settings."""
    from app.config import get_settings

    s = get_settings()
    resp_cache = LLMResponseCache(
        max_items=getattr(s, "LLM_RESPONSE_CACHE_MAX_ITEMS", 512),
        max_bytes=getattr(s, "LLM_RESPONSE_CACHE_MAX_BYTES", 8 * 1024 * 1024),
        ttl_seconds=getattr(s, "LLM_RESPONSE_CACHE_TTL_SECONDS", 1800),
    )
    emb_cache = EmbeddingCache(
        max_items=getattr(s, "EMBEDDING_CACHE_MAX_ITEMS", 1024),
        ttl_seconds=getattr(s, "EMBEDDING_CACHE_TTL_SECONDS", 3600),
    )
    limiter = LLMConcurrencyLimiter(
        max_concurrent=getattr(s, "LLM_MAX_CONCURRENT_REQUESTS", 2),
        wait_timeout=getattr(s, "LLM_QUEUE_WAIT_TIMEOUT", 15.0),
    )
    return resp_cache, emb_cache, limiter


llm_response_cache, embedding_cache, llm_concurrency_limiter = create_default_caches()
