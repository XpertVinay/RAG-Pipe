import os
import socket
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
import httpx
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_ollama import ChatOllama, OllamaEmbeddings

from app.config import get_settings
from app.core.exceptions import ProviderUnavailableError
from app.core.logging import logger
from app.providers.base import BaseChatProvider, BaseEmbeddingProvider

settings = get_settings()

_cached_effective_url: Optional[str] = None
_URL_CACHE_TTL_SECONDS: float = 60.0
_resolved_url_cache: Dict[str, Tuple[str, float]] = {}


def _probe_socket(url: str, timeout: float = 0.3) -> bool:
    """Fast non-blocking check if target host:port is reachable."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 11434
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def invalidate_effective_ollama_url() -> None:
    """Clear cached Ollama URL to force re-probing on connection failures."""
    global _cached_effective_url
    _cached_effective_url = None
    _resolved_url_cache.clear()


def get_effective_ollama_url(base_url: Optional[str] = None) -> str:
    """Resolve reachable Ollama URL whether running in Docker, on host, or container network."""
    global _cached_effective_url
    cache_key = (base_url or "__default__").rstrip("/")
    now = time.monotonic()
    cached_entry = _resolved_url_cache.get(cache_key)
    if cached_entry and (now - cached_entry[1]) < _URL_CACHE_TTL_SECONDS:
        return cached_entry[0]
    if _cached_effective_url and not base_url:
        return _cached_effective_url

    configured_url = (base_url or settings.OLLAMA_BASE_URL).rstrip("/")
    is_docker = os.path.exists("/.dockerenv") or os.environ.get("RUNNING_IN_DOCKER") == "true"

    # Normalize localhost in docker if needed
    normalized_url = configured_url
    if is_docker and ("localhost" in configured_url or "127.0.0.1" in configured_url):
        normalized_url = configured_url.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")
    elif not is_docker and "host.docker.internal" in configured_url:
        normalized_url = configured_url.replace("host.docker.internal", "localhost")

    # If normalized configured URL is directly reachable, use it
    if _probe_socket(normalized_url):
        logger.info(f"Ollama connected directly via configured URL: '{normalized_url}'")
        _resolved_url_cache[cache_key] = (normalized_url, now)
        _resolved_url_cache[normalized_url] = (normalized_url, now)
        if not base_url:
            _cached_effective_url = normalized_url
        return normalized_url

    # Check candidates for resilient local LLM resolution (deduplicated, preserving order)
    raw_candidates: List[str] = ["http://host.docker.internal:11434"]
    if is_docker:
        raw_candidates.extend([
            "http://ollama:11434",               # Docker network service name
            "http://172.17.0.1:11434",            # Standard Linux docker0 host bridge
        ])
    else:
        raw_candidates.extend([
            "http://localhost:11434",
            "http://127.0.0.1:11434",
        ])

    candidates = list(dict.fromkeys(raw_candidates))
    for cand in candidates:
        if cand != normalized_url and _probe_socket(cand):
            logger.info(
                f"Auto-resolved reachable Ollama URL at '{cand}' (configured '{configured_url}' was unreachable)"
            )
            _resolved_url_cache[cache_key] = (cand, now)
            _resolved_url_cache[cand] = (cand, now)
            if not base_url:
                _cached_effective_url = cand
            return cand

    # Default to normalized URL if probing candidates failed (cache briefly to avoid repeated stalls)
    logger.warning(f"Ollama socket probe failed for all candidates. Falling back to: '{normalized_url}'")
    _resolved_url_cache[cache_key] = (normalized_url, now)
    return normalized_url


class OllamaChatProvider(BaseChatProvider):
    """Local Ollama chat inference provider optimized for local LLM inference."""

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = get_effective_ollama_url(base_url)
        self.timeout = float(getattr(settings, "OLLAMA_TIMEOUT", 300.0))
        self.keep_alive = getattr(settings, "OLLAMA_KEEP_ALIVE", "60m")
        self._cached_models: Optional[List[str]] = None

    def get_chat_model(
        self,
        model_name: Optional[str] = None,
        temperature: float = 0.2,
        streaming: bool = True,
        **kwargs: Any,
    ) -> BaseChatModel:
        model = model_name or settings.DEFAULT_CHAT_MODEL
        self.base_url = get_effective_ollama_url(self.base_url)
        keep_alive = kwargs.pop("keep_alive", self.keep_alive)
        num_thread = kwargs.pop("num_thread", getattr(settings, "OLLAMA_NUM_THREADS", None))
        repeat_penalty = kwargs.pop("repeat_penalty", getattr(settings, "OLLAMA_REPEAT_PENALTY", 1.18))
        repeat_last_n = kwargs.pop("repeat_last_n", getattr(settings, "OLLAMA_REPEAT_LAST_N", 64))
        num_predict = kwargs.pop("num_predict", getattr(settings, "OLLAMA_NUM_PREDICT", 1024))
        num_ctx = kwargs.pop("num_ctx", getattr(settings, "OLLAMA_NUM_CTX", 4096))
        top_p = kwargs.pop("top_p", getattr(settings, "OLLAMA_TOP_P", 0.9))

        extra_params: Dict[str, Any] = {}
        if num_thread is not None:
            extra_params["num_thread"] = num_thread
        if repeat_penalty is not None:
            extra_params["repeat_penalty"] = float(repeat_penalty)
        if repeat_last_n is not None:
            extra_params["repeat_last_n"] = int(repeat_last_n)
        if num_predict is not None:
            extra_params["num_predict"] = int(num_predict)
        if num_ctx is not None:
            extra_params["num_ctx"] = int(num_ctx)
        if top_p is not None:
            extra_params["top_p"] = float(top_p)
        client_kwargs = dict(kwargs.pop("client_kwargs", {}))
        if "timeout" not in client_kwargs:
            client_kwargs["timeout"] = httpx.Timeout(self.timeout, connect=10.0)
        sync_client_kwargs = dict(kwargs.pop("sync_client_kwargs", client_kwargs))
        if "timeout" not in sync_client_kwargs:
            sync_client_kwargs["timeout"] = httpx.Timeout(self.timeout, connect=10.0)
        async_client_kwargs = dict(kwargs.pop("async_client_kwargs", client_kwargs))
        if "timeout" not in async_client_kwargs:
            async_client_kwargs["timeout"] = httpx.Timeout(self.timeout, connect=10.0)

        try:
            return ChatOllama(
                base_url=self.base_url,
                model=model,
                temperature=temperature,
                streaming=streaming,
                client_kwargs=client_kwargs,
                sync_client_kwargs=sync_client_kwargs,
                async_client_kwargs=async_client_kwargs,
                keep_alive=keep_alive,
                **extra_params,
                **kwargs,
            )
        except Exception as e:
            logger.error(f"Failed to initialize ChatOllama model '{model}': {e}")
            raise ProviderUnavailableError(f"Ollama chat provider error: {str(e)}")

    async def check_health(self) -> Dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/api/tags"
        try:
            timeout = httpx.Timeout(connect=1.0, read=2.0, write=2.0, pool=1.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    data = response.json()
                    models = [m.get("name") for m in data.get("models", [])]
                    self._cached_models = models
                    return {
                        "status": "healthy",
                        "available": True,
                        "url": self.base_url,
                        "models": models,
                    }
                return {
                    "status": "degraded",
                    "available": False,
                    "message": f"Ollama returned HTTP status {response.status_code}",
                }
        except Exception as e:
            return {
                "status": "unhealthy",
                "available": False,
                "message": f"Could not reach Ollama server at {self.base_url}: {str(e)}",
            }

    async def list_available_models(self) -> List[str]:
        if self._cached_models:
            return self._cached_models
        health = await self.check_health()
        return health.get("models", [settings.DEFAULT_CHAT_MODEL])

    async def warmup_models(
        self,
        chat_model: Optional[str] = None,
        embedding_model: Optional[str] = None,
    ) -> None:
        """Pre-load chat and embedding models into Ollama memory to prevent cold-start stalls."""
        base = self.base_url.rstrip("/")
        chat_name = chat_model or settings.DEFAULT_CHAT_MODEL
        emb_name = embedding_model or settings.DEFAULT_EMBEDDING_MODEL
        timeout = httpx.Timeout(connect=3.0, read=60.0, write=5.0, pool=3.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                await client.post(
                    f"{base}/api/generate",
                    json={"model": chat_name, "prompt": "", "keep_alive": self.keep_alive},
                )
                await client.post(
                    f"{base}/api/embed",
                    json={"model": emb_name, "input": "warmup", "keep_alive": self.keep_alive},
                )
            logger.info(f"Ollama warmup completed for chat='{chat_name}', embedding='{emb_name}'")
        except Exception as e:
            logger.debug(f"Ollama warmup skipped or non-fatal notice: {e}")


def _parse_keep_alive_seconds(val: Any) -> Optional[int]:
    """Parse string durations like '60m', '1h', or '3600' into integer seconds for OllamaEmbeddings."""
    if val is None:
        return None
    if isinstance(val, int):
        return val
    val_str = str(val).strip().lower()
    if val_str.endswith("s"):
        return int(val_str[:-1])
    if val_str.endswith("m"):
        return int(val_str[:-1]) * 60
    if val_str.endswith("h"):
        return int(val_str[:-1]) * 3600
    if val_str.endswith("d"):
        return int(val_str[:-1]) * 86400
    try:
        return int(val_str)
    except ValueError:
        return 3600


class OllamaEmbeddingProvider(BaseEmbeddingProvider):
    """Local Ollama embedding provider optimized for local embeddings with custom batching and timeout."""

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = get_effective_ollama_url(base_url)
        self.timeout = float(getattr(settings, "OLLAMA_TIMEOUT", 300.0))
        self.keep_alive = getattr(settings, "OLLAMA_KEEP_ALIVE", "60m")

    def get_embeddings(
        self,
        model_name: Optional[str] = None,
        **kwargs: Any,
    ) -> Embeddings:
        model = model_name or settings.DEFAULT_EMBEDDING_MODEL
        self.base_url = get_effective_ollama_url(self.base_url)
        try:
            client_kwargs = dict(kwargs.pop("client_kwargs", {}))
            if "timeout" not in client_kwargs:
                client_kwargs["timeout"] = httpx.Timeout(self.timeout, connect=10.0)

            sync_client_kwargs = dict(kwargs.pop("sync_client_kwargs", client_kwargs))
            if "timeout" not in sync_client_kwargs:
                sync_client_kwargs["timeout"] = httpx.Timeout(self.timeout, connect=10.0)

            raw_keep_alive = kwargs.pop("keep_alive", self.keep_alive)
            keep_alive_sec = _parse_keep_alive_seconds(raw_keep_alive)

            num_thread = kwargs.pop("num_thread", getattr(settings, "OLLAMA_NUM_THREADS", None))
            extra_params: Dict[str, Any] = {}
            if num_thread is not None:
                extra_params["num_thread"] = num_thread

            return OllamaEmbeddings(
                base_url=self.base_url,
                model=model,
                client_kwargs=client_kwargs,
                sync_client_kwargs=sync_client_kwargs,
                keep_alive=keep_alive_sec,
                **extra_params,
                **kwargs,
            )
        except Exception as e:
            logger.error(f"Failed to initialize OllamaEmbeddings model '{model}': {e}")
            raise ProviderUnavailableError(f"Ollama embedding provider error: {str(e)}")

    async def check_health(self) -> Dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/api/tags"
        try:
            timeout = httpx.Timeout(connect=1.0, read=2.0, write=2.0, pool=1.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    return {"status": "healthy", "available": True}
                return {"status": "unhealthy", "available": False}
        except Exception as e:
            return {"status": "unhealthy", "available": False, "message": str(e)}
