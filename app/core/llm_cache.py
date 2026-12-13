"""Bounded LRU+TTL caches for LLM responses and query embeddings, plus VPS concurrency bulkhead."""

import asyncio
import hashlib
import math
import sys
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two numeric vectors safely."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


@dataclass
class CachedLLMResponse:
    """Cached final response payload for an identical or semantically equivalent query and document scope."""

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
    meaning_key: Optional[str] = None
    scope_key: Optional[str] = None
    query_embedding: Optional[Tuple[float, ...]] = None
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0

    def approximate_bytes(self) -> int:
        size = sys.getsizeof(self) + sys.getsizeof(self.answer) + sys.getsizeof(self.cache_key)
        if self.query_embedding:
            size += len(self.query_embedding) * 8
        for c in self.citations:
            size += sys.getsizeof(c) + sys.getsizeof(str(c.get("excerpt", "")))
        return size

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at <= 0:
            return False
        return (now or time.time()) > self.expires_at


class LLMResponseCache:
    """Thread/async-safe bounded LRU+TTL cache with exact, meaning-key, and semantic embedding matching."""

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
        self._meaning_index: Dict[str, str] = {}
        self._total_bytes: int = 0
        self.hits: int = 0
        self.meaning_hits: int = 0
        self.semantic_hits: int = 0
        self.misses: int = 0

    @staticmethod
    def make_scope_key(
        room_id: Optional[str],
        document_ids: Optional[Sequence[str]],
        provider: str,
        model: str,
        top_k: int = 4,
    ) -> str:
        docs_part = ",".join(sorted(document_ids)) if document_ids else "none"
        return f"{room_id or 'global'}|{docs_part}|{(provider or '').lower()}|{(model or '').lower()}|{top_k}"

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

    @classmethod
    def make_meaning_key(
        cls,
        meaning_query: str,
        room_id: Optional[str],
        document_ids: Optional[Sequence[str]],
        provider: str,
        model: str,
        top_k: int = 4,
    ) -> str:
        norm_m = " ".join((meaning_query or "").lower().strip().split())
        scope = cls.make_scope_key(room_id, document_ids, provider, model, top_k)
        return hashlib.sha256(f"{scope}|meaning|{norm_m}".encode("utf-8")).hexdigest()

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

    def get_with_semantic(
        self,
        query: str,
        meaning_query: Optional[str] = None,
        room_id: Optional[str] = None,
        document_ids: Optional[List[str]] = None,
        provider: str = "",
        model: str = "",
        top_k: int = 4,
        query_vector: Optional[Sequence[float]] = None,
        similarity_threshold: float = 0.94,
        semantic_intent: Optional[str] = None,
    ) -> Tuple[Optional[CachedLLMResponse], str]:
        """Lookup response by exact query -> normalized meaning key -> scoped semantic cosine similarity."""
        exact_key = self.make_key(query, room_id, document_ids, provider, model, top_k)
        entry = self._entries.get(exact_key)
        now = time.time()
        if entry is not None:
            if entry.is_expired(now):
                self._evict_key(exact_key)
            else:
                self._entries.move_to_end(exact_key)
                self.hits += 1
                return entry, "exact"

        if meaning_query:
            m_key = self.make_meaning_key(meaning_query, room_id, document_ids, provider, model, top_k)
            mapped_key = self._meaning_index.get(m_key)
            if mapped_key and mapped_key in self._entries:
                m_entry = self._entries[mapped_key]
                if m_entry.is_expired(now):
                    self._evict_key(mapped_key)
                elif semantic_intent is None or m_entry.semantic_intent in (None, semantic_intent):
                    self._entries.move_to_end(mapped_key)
                    self.hits += 1
                    self.meaning_hits += 1
                    return m_entry, "meaning"

        # Skip degenerate constant-component vectors (e.g. [v, v, ..., v]) that carry no directional meaning
        has_directional_vec = bool(
            query_vector and len({round(float(x), 6) for x in query_vector}) > 1
        )
        if has_directional_vec:
            target_scope = self.make_scope_key(room_id, document_ids, provider, model, top_k)
            best_entry: Optional[CachedLLMResponse] = None
            best_sim: float = 0.0
            expired_keys: List[str] = []

            for k, cand in reversed(list(self._entries.items())):
                if cand.is_expired(now):
                    expired_keys.append(k)
                    continue
                if cand.scope_key != target_scope or not cand.query_embedding:
                    continue
                if semantic_intent is not None and cand.semantic_intent not in (None, semantic_intent):
                    continue
                if len({round(float(x), 6) for x in cand.query_embedding}) <= 1:
                    continue
                sim = cosine_similarity(query_vector, cand.query_embedding)
                if sim >= similarity_threshold and sim > best_sim:
                    best_sim = sim
                    best_entry = cand

            for ek in expired_keys:
                self._evict_key(ek)

            if best_entry is not None:
                self._entries.move_to_end(best_entry.cache_key)
                self.hits += 1
                self.semantic_hits += 1
                return best_entry, "semantic"

        self.misses += 1
        return None, "miss"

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
            oldest_key, oldest_entry = self._entries.popitem(last=False)
            if oldest_entry.meaning_key and self._meaning_index.get(oldest_entry.meaning_key) == oldest_key:
                self._meaning_index.pop(oldest_entry.meaning_key, None)
            self._total_bytes = max(0, self._total_bytes - oldest_entry.approximate_bytes())

        self._entries[entry.cache_key] = entry
        if entry.meaning_key:
            self._meaning_index[entry.meaning_key] = entry.cache_key
        self._total_bytes += entry_bytes

    def _evict_key(self, cache_key: str) -> None:
        entry = self._entries.pop(cache_key, None)
        if entry is not None:
            if entry.meaning_key and self._meaning_index.get(entry.meaning_key) == cache_key:
                self._meaning_index.pop(entry.meaning_key, None)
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
        self._meaning_index.clear()
        self._total_bytes = 0

    def has_semantic_candidates(
        self,
        room_id: Optional[str],
        document_ids: Optional[Sequence[str]],
        provider: str,
        model: str,
        top_k: int = 4,
    ) -> bool:
        """Return True if at least one non-expired entry with an embedding exists in the exact target scope."""
        target_scope = self.make_scope_key(room_id, document_ids, provider, model, top_k)
        now = time.time()
        return any(
            cand.scope_key == target_scope and cand.query_embedding and not cand.is_expired(now)
            for cand in self._entries.values()
        )

    def get_stats(self) -> Dict[str, Any]:
        return {
            "items": len(self._entries),
            "max_items": self.max_items,
            "total_bytes": self._total_bytes,
            "max_bytes": self.max_bytes,
            "hits": self.hits,
            "meaning_hits": self.meaning_hits,
            "semantic_hits": self.semantic_hits,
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

    def has_semantic_candidates(
        self,
        room_id: Optional[str],
        document_ids: Optional[Sequence[str]],
        provider: str,
        model: str,
        top_k: int = 4,
    ) -> bool:
        """Return True if at least one non-expired entry with an embedding exists in the exact target scope."""
        target_scope = self.make_scope_key(room_id, document_ids, provider, model, top_k)
        now = time.time()
        return any(
            cand.scope_key == target_scope and cand.query_embedding and not cand.is_expired(now)
            for cand in self._entries.values()
        )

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


async def _get_or_embed_query(text: str) -> Optional[Tuple[float, ...]]:
    """Lookup query vector in EmbeddingCache or compute once via ModelFactory and cache it."""
    if not text:
        return None
    from app.config import get_settings
    from app.providers.factory import ModelFactory

    s = get_settings()
    emb_prov = (getattr(s, "DEFAULT_EMBEDDING_PROVIDER", "ollama") or "ollama").lower()
    emb_model = (getattr(s, "DEFAULT_EMBEDDING_MODEL", "default") or "default").lower()

    cached_vec = embedding_cache.get(emb_prov, emb_model, text)
    if cached_vec:
        return tuple(float(x) for x in cached_vec)

    try:
        emb = ModelFactory.get_embeddings()
        vec = await asyncio.to_thread(emb.embed_query, text)
        if isinstance(vec, list) and vec:
            embedding_cache.put(emb_prov, emb_model, text, vec)
            return tuple(float(x) for x in vec)
    except Exception:
        return None
    return None


async def lookup_cached_response(
    query: str,
    meaning_query: Optional[str],
    room_id: Optional[str],
    document_ids: Optional[List[str]],
    provider: str,
    model: str,
    top_k: int,
    chat_history: Optional[List[Dict[str, str]]],
    temperature: float,
    has_visualization: bool = False,
    semantic_intent: Optional[str] = None,
    is_greeting: bool = False,
) -> Tuple[Optional[CachedLLMResponse], str, Optional[Tuple[float, ...]]]:
    """Check exact, meaning-key, and scoped semantic cache; returns (entry, hit_type, query_vec)."""
    from app.config import get_settings

    s = get_settings()
    eligible = (
        getattr(s, "LLM_RESPONSE_CACHE_ENABLED", True)
        and temperature <= 0.3
        and not chat_history
        and not has_visualization
        and not is_greeting
    )
    if not eligible:
        return None, "ineligible", None

    # 1. O(1) Exact + Meaning-key lookup first
    entry, hit_type = llm_response_cache.get_with_semantic(
        query=query,
        meaning_query=meaning_query,
        room_id=room_id,
        document_ids=document_ids,
        provider=provider,
        model=model,
        top_k=top_k,
        query_vector=None,
        semantic_intent=semantic_intent,
    )
    if entry is not None:
        return entry, hit_type, None

    # 2. Scoped semantic lookup only if candidates exist in the same scope
    if getattr(s, "SEMANTIC_CACHE_ENABLED", True) and llm_response_cache.has_semantic_candidates(
        room_id=room_id,
        document_ids=document_ids,
        provider=provider,
        model=model,
        top_k=top_k,
    ):
        embed_text = meaning_query or query
        q_vec = await _get_or_embed_query(embed_text)
        if q_vec:
            thresh = float(getattr(s, "SEMANTIC_CACHE_SIMILARITY_THRESHOLD", 0.94))
            entry, hit_type = llm_response_cache.get_with_semantic(
                query=query,
                meaning_query=meaning_query,
                room_id=room_id,
                document_ids=document_ids,
                provider=provider,
                model=model,
                top_k=top_k,
                query_vector=q_vec,
                similarity_threshold=thresh,
                semantic_intent=semantic_intent,
            )
            return entry, hit_type, q_vec

    return None, "miss", None


def store_cached_response(
    query: str,
    meaning_query: Optional[str],
    answer: str,
    citations: List[Dict[str, Any]],
    response_type: str,
    intent: str,
    semantic_intent: Optional[str],
    semantic_intent_label: Optional[str],
    generation_grounded: bool,
    room_id: Optional[str],
    document_ids: Optional[List[str]],
    provider: str,
    model: str,
    top_k: int,
    query_vector: Optional[Tuple[float, ...]] = None,
) -> None:
    """Persist an eligible response into exact, meaning-key, and semantic cache indices."""
    from app.config import get_settings

    if not answer or intent in ("greeting", "guardrail_blocked", "app_creation", "invalid", "error"):
        return

    s = get_settings()
    if not getattr(s, "LLM_RESPONSE_CACHE_ENABLED", True):
        return

    # Reuse already-computed embedding from EmbeddingCache if not passed in
    vec_tuple = query_vector
    if vec_tuple is None and getattr(s, "SEMANTIC_CACHE_ENABLED", True):
        emb_prov = (getattr(s, "DEFAULT_EMBEDDING_PROVIDER", "ollama") or "ollama").lower()
        emb_model = (getattr(s, "DEFAULT_EMBEDDING_MODEL", "default") or "default").lower()
        cached_vec = embedding_cache.get(emb_prov, emb_model, meaning_query or query)
        if cached_vec:
            vec_tuple = tuple(float(x) for x in cached_vec)

    exact_key = llm_response_cache.make_key(
        query=query,
        room_id=room_id,
        document_ids=document_ids,
        provider=provider,
        model=model,
        top_k=top_k,
    )
    m_key = (
        llm_response_cache.make_meaning_key(
            meaning_query=meaning_query,
            room_id=room_id,
            document_ids=document_ids,
            provider=provider,
            model=model,
            top_k=top_k,
        )
        if meaning_query
        else None
    )
    scope_key = llm_response_cache.make_scope_key(
        room_id=room_id,
        document_ids=document_ids,
        provider=provider,
        model=model,
        top_k=top_k,
    )
    llm_response_cache.put(
        CachedLLMResponse(
            cache_key=exact_key,
            answer=answer,
            citations=citations,
            response_type=response_type,
            intent=intent,
            semantic_intent=semantic_intent,
            semantic_intent_label=semantic_intent_label,
            meaning_query=meaning_query,
            generation_grounded=generation_grounded,
            room_id=room_id,
            document_ids=tuple(sorted(document_ids)) if document_ids else (),
            meaning_key=m_key,
            scope_key=scope_key,
            query_embedding=vec_tuple,
        )
    )
