"""Model factory for dynamic LLM and Embedding provider resolution."""

from typing import Any, Dict, List, Optional
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel

from app.config import get_settings
from app.core.exceptions import ProviderUnavailableError
from app.core.logging import logger
from app.providers.anthropic import AnthropicChatProvider
from app.providers.base import BaseChatProvider, BaseEmbeddingProvider
from app.providers.gemini import GeminiChatProvider, GeminiEmbeddingProvider
from app.providers.ollama import OllamaChatProvider, OllamaEmbeddingProvider
from app.providers.openai import OpenAIChatProvider, OpenAIEmbeddingProvider
from app.schemas.health import ProviderInfo

settings = get_settings()


class ModelFactory:
    """Factory to instantiate and check chat and embedding providers."""

    _chat_providers: Dict[str, BaseChatProvider] = {}
    _embedding_providers: Dict[str, BaseEmbeddingProvider] = {}
    _cached_chat_models: Dict[str, BaseChatModel] = {}

    UTILITY_MODEL_MAP: Dict[str, str] = {
        "openai": "gpt-4o-mini",
        "openai-compatible": "gpt-4o-mini",
        "gemini": "gemini-2.5-flash",
        "google": "gemini-2.5-flash",
        "anthropic": "claude-3-5-haiku-20241022",
    }

    INTENT_TOKEN_BUDGETS: Dict[str, int] = {
        "greeting": 160,
        "factual_inquiry": 384,
        "creative_drafting": 768,
        "strategic_advisory": 768,
        "troubleshooting_diagnosis": 896,
        "comparative_analysis": 896,
        "procedural_guide": 896,
        "general_qa": 768,
        "summarization_synthesis": 1536,
        "technical_code": 1536,
        "app_creation": 1536,
    }

    @classmethod
    def _init_providers(cls) -> None:
        if not cls._chat_providers:
            cls._chat_providers = {
                "ollama": OllamaChatProvider(),
                "openai": OpenAIChatProvider(),
                "openai-compatible": OpenAIChatProvider(
                    api_key=settings.OPENAI_API_KEY,
                    base_url=settings.OPENAI_BASE_URL,
                ),
                "anthropic": AnthropicChatProvider(),
                "gemini": GeminiChatProvider(),
                "google": GeminiChatProvider(),
            }

        if not cls._embedding_providers:
            cls._embedding_providers = {
                "ollama": OllamaEmbeddingProvider(),
                "openai": OpenAIEmbeddingProvider(),
                "gemini": GeminiEmbeddingProvider(),
                "google": GeminiEmbeddingProvider(),
            }

    @classmethod
    def get_chat_model(
        cls,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: float = 0.2,
        streaming: bool = True,
        **kwargs: Any,
    ) -> BaseChatModel:
        """Resolve and instantiate the requested chat model."""
        cls._init_providers()
        name = (provider_name or settings.DEFAULT_CHAT_PROVIDER).lower()
        provider = cls._chat_providers.get(name)

        if not provider:
            raise ProviderUnavailableError(
                f"Unknown or unsupported chat provider: '{name}'. Supported: {list(cls._chat_providers.keys())}"
            )

        # Normalize token-limit kwargs across providers (max_tokens <-> num_predict <-> max_output_tokens)
        norm_kwargs = dict(kwargs)
        max_tok = norm_kwargs.pop("max_tokens", None)
        if max_tok is None and "num_predict" in norm_kwargs and name != "ollama":
            max_tok = norm_kwargs.pop("num_predict")
        if max_tok is not None:
            if name == "ollama":
                norm_kwargs.setdefault("num_predict", int(max_tok))
            elif name in ("gemini", "google"):
                norm_kwargs.setdefault("max_output_tokens", int(max_tok))
            else:
                norm_kwargs.setdefault("max_tokens", int(max_tok))

        # Pool chat model instances when only standard inference args are used
        poolable_keys = {"num_predict", "num_ctx", "keep_alive", "max_tokens", "max_output_tokens"}
        extra_keys = set(norm_kwargs.keys()) - poolable_keys
        cache_key = None
        if not extra_keys:
            num_pred = norm_kwargs.get("num_predict", norm_kwargs.get("max_tokens", norm_kwargs.get("max_output_tokens", "")))
            num_ctx = norm_kwargs.get("num_ctx", "")
            cache_key = f"{name}:{(model_name or 'default').lower()}:{round(float(temperature), 2)}:{bool(streaming)}:{num_pred}:{num_ctx}"
            cached_model = cls._cached_chat_models.get(cache_key)
            if cached_model is not None:
                return cached_model

        logger.info(f"Instantiating chat model with provider='{name}', model='{model_name or 'default'}'")
        chat_model = provider.get_chat_model(
            model_name=model_name,
            temperature=temperature,
            streaming=streaming,
            **norm_kwargs,
        )

        if settings.is_llm_logging_enabled:
            from app.core.llm_logging import get_llm_logging_callback_handler
            handler = get_llm_logging_callback_handler(provider=name, model=model_name)
            current_callbacks = getattr(chat_model, "callbacks", None)
            if current_callbacks is None:
                chat_model.callbacks = [handler]
            elif isinstance(current_callbacks, list):
                if handler not in current_callbacks:
                    chat_model.callbacks.append(handler)
            elif hasattr(current_callbacks, "add_handler"):
                current_callbacks.add_handler(handler)

        if cache_key is not None:
            cls._cached_chat_models[cache_key] = chat_model

        return chat_model

    @classmethod
    def get_intent_token_budget(cls, semantic_intent: Optional[str], intent: str = "qa") -> Optional[int]:
        """Return dynamically scaled output token budget for a query's intent."""
        s = get_settings()
        if not getattr(s, "DYNAMIC_MAX_TOKENS_ENABLED", True):
            return None
        if intent in ("greeting", "app_creation"):
            return cls.INTENT_TOKEN_BUDGETS.get(intent, 768)
        return cls.INTENT_TOKEN_BUDGETS.get(semantic_intent or "general_qa", 768)

    @classmethod
    def resolve_utility_model_spec(
        cls,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> tuple[str, Optional[str]]:
        """Resolve fast/low-cost utility (provider, model) for auxiliary steps (grading, rewrite, decomposition)."""
        s = get_settings()
        base_provider = (provider_name or s.DEFAULT_CHAT_PROVIDER).lower()
        if not getattr(s, "ENABLE_UTILITY_MODEL_ROUTING", True):
            return base_provider, model_name

        util_provider = (getattr(s, "UTILITY_CHAT_PROVIDER", None) or base_provider).lower()
        explicit_model = getattr(s, "UTILITY_CHAT_MODEL", None)
        if explicit_model:
            return util_provider, explicit_model

        if util_provider == "ollama":
            ollama_util = getattr(s, "OLLAMA_UTILITY_MODEL", None)
            return util_provider, (ollama_util or model_name or s.DEFAULT_CHAT_MODEL)

        mapped_model = cls.UTILITY_MODEL_MAP.get(util_provider)
        return util_provider, (mapped_model or model_name)

    @classmethod
    def get_utility_chat_model(
        cls,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: float = 0.0,
        streaming: bool = False,
        **kwargs: Any,
    ) -> BaseChatModel:
        """Instantiate a fast/low-cost chat model for internal auxiliary tasks with safe fallback."""
        util_provider, util_model = cls.resolve_utility_model_spec(provider_name, model_name)
        try:
            return cls.get_chat_model(
                provider_name=util_provider,
                model_name=util_model,
                temperature=temperature,
                streaming=streaming,
                **kwargs,
            )
        except Exception as e:
            logger.debug(f"Utility model '{util_provider}/{util_model}' fallback to primary model: {e}")
            return cls.get_chat_model(
                provider_name=provider_name,
                model_name=model_name,
                temperature=temperature,
                streaming=streaming,
                **kwargs,
            )

    _cached_embeddings: Dict[str, Embeddings] = {}

    @classmethod
    def get_embeddings(
        cls,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        **kwargs: Any,
    ) -> Embeddings:
        """Resolve, instantiate, and cache the requested embedding model."""
        cls._init_providers()
        name = (provider_name or settings.DEFAULT_EMBEDDING_PROVIDER).lower()
        model = (model_name or "").lower()
        cache_key = f"{name}:{model}"

        # Return cached instance if no custom kwargs are passed
        if not kwargs and cache_key in cls._cached_embeddings:
            return cls._cached_embeddings[cache_key]

        provider = cls._embedding_providers.get(name)
        if not provider:
            raise ProviderUnavailableError(
                f"Unknown or unsupported embedding provider: '{name}'. Supported: {list(cls._embedding_providers.keys())}"
            )

        logger.info(f"Instantiating embeddings with provider='{name}', model='{model_name or 'default'}'")
        emb = provider.get_embeddings(model_name=model_name, **kwargs)
        if not kwargs:
            cls._cached_embeddings[cache_key] = emb
        return emb

    _providers_info_cache: Optional[Dict[str, List[ProviderInfo]]] = None
    _providers_info_cache_time: float = 0.0

    @classmethod
    async def get_providers_info(cls, force_refresh: bool = False, cache_ttl: float = 60.0) -> Dict[str, List[ProviderInfo]]:
        """Collect capabilities and health of all registered providers concurrently with TTL caching."""
        import asyncio
        import time

        now = time.time()
        if not force_refresh and cls._providers_info_cache is not None and (now - cls._providers_info_cache_time < cache_ttl):
            return cls._providers_info_cache

        cls._init_providers()

        async def check_chat(name: str, provider: BaseChatProvider) -> ProviderInfo:
            try:
                health = await provider.check_health()
                models = await provider.list_available_models()
                return ProviderInfo(
                    name=name,
                    configured=health.get("available", False) or bool(health.get("configured", False)),
                    available=health.get("available", False),
                    models=models,
                    default_model=settings.DEFAULT_CHAT_MODEL if name == "ollama" else ("gemini-2.5-flash" if name == "gemini" else (models[0] if models else None)),
                    note=health.get("message"),
                )
            except Exception as e:
                return ProviderInfo(
                    name=name,
                    configured=False,
                    available=False,
                    models=[],
                    note=str(e),
                )

        async def check_embedding(name: str, provider: BaseEmbeddingProvider) -> ProviderInfo:
            try:
                health = await provider.check_health()
                if name == "ollama":
                    emb_models = [settings.DEFAULT_EMBEDDING_MODEL]
                    default_emb = settings.DEFAULT_EMBEDDING_MODEL
                elif name == "gemini":
                    emb_models = ["models/gemini-embedding-001", "models/gemini-embedding-2-preview"]
                    default_emb = "models/gemini-embedding-001"
                else:
                    emb_models = ["text-embedding-3-small"]
                    default_emb = "text-embedding-3-small"

                return ProviderInfo(
                    name=name,
                    configured=health.get("available", False) or bool(health.get("configured", False)),
                    available=health.get("available", False),
                    models=emb_models,
                    default_model=default_emb,
                )
            except Exception as e:
                return ProviderInfo(
                    name=name,
                    configured=False,
                    available=False,
                    models=[],
                    note=str(e),
                )

        chat_tasks = [check_chat(name, prov) for name, prov in cls._chat_providers.items() if name != "google"]
        embedding_tasks = [check_embedding(name, prov) for name, prov in cls._embedding_providers.items() if name != "google"]

        chat_results, embedding_results = await asyncio.gather(
            asyncio.gather(*chat_tasks),
            asyncio.gather(*embedding_tasks),
        )

        result = {"chat": list(chat_results), "embedding": list(embedding_results)}
        cls._providers_info_cache = result
        cls._providers_info_cache_time = now
        return result
