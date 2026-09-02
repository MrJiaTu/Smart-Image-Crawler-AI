"""
LLM API Client
===============

Supports Doubao, DeepSeek and LM Studio local model.
Provides unified interface for keyword expansion and image quality evaluation.
"""

import io
import json
import time
import base64
import logging
import requests
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from abc import ABC, abstractmethod

from config import LLM_CONFIG, CONFIG
from prompt_manager import prompt_manager
from json_utils import (
    extract_json_from_text,
    parse_evaluation_response,
    parse_keywords_response,
)

logger = logging.getLogger(__name__)


class BaseLLMClient(ABC):
    """Abstract base class for LLM clients."""

    @abstractmethod
    def chat_completion(self, messages: List[Dict]) -> str:
        """Chat completion interface."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """Check whether the model service is reachable."""
        ...

    def generate_text(self, prompt: str) -> str:
        """Simple text generation convenience wrapper."""
        messages = [{"role": "user", "content": prompt}]
        return self.chat_completion(messages)


# ------------------------------------------------------------------ #
#  Doubao client                                                       #
# ------------------------------------------------------------------ #

class DoubaoClient(BaseLLMClient):
    """Doubao API client (supports both SDK and direct HTTP)."""

    def __init__(self):
        self.api_key = LLM_CONFIG.doubao_api_key
        self.api_url = LLM_CONFIG.doubao_api_url
        self.model = LLM_CONFIG.doubao_model
        self._client = None
        self._use_sdk: Optional[bool] = None

    def _get_client(self):
        """Lazily initialise SDK client."""
        if self._client is None:
            try:
                from volcenginesdkarkruntime import Ark
                self._client = Ark(base_url=self.api_url, api_key=self.api_key)
                self._use_sdk = True
            except ImportError:
                self._use_sdk = False
        return self._client

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _chat_completion_via_http(
        self, messages: List[Dict], model: str = None,
        temperature: float = None, max_tokens: int = None,
    ) -> str:
        """Call Doubao API via direct HTTP request."""
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        data = {"model": model or self.model, "messages": messages}
        if temperature is not None:
            data["temperature"] = temperature
        if max_tokens is not None:
            data["max_tokens"] = max_tokens
        # Split timeout: 10s connect, 60s read, avoiding a single hang blocking for 120s
        response = requests.post(
            f"{self.api_url}/chat/completions",
            headers=headers, json=data, timeout=(10, 60),
        )
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            # Include the response body to help locate configuration issues
            # such as a nonexistent model ID
            raise requests.exceptions.HTTPError(
                f"{e} | response: {response.text[:300]}"
            ) from e
        result = response.json()
        return result["choices"][0]["message"]["content"]

    def chat_completion(self, messages: List[Dict]) -> str:
        """Call Doubao API with retry logic (SDK + HTTP fallback)."""
        if not self.is_available():
            raise RuntimeError("Doubao API Key not configured")

        max_retries = 3
        for attempt in range(max_retries):
            try:
                if self._use_sdk is None:
                    self._get_client()

                if self._use_sdk:
                    response = self._client.chat.completions.create(
                        model=self.model, messages=messages,
                    )
                    return response.choices[0].message.content
                else:
                    return self._chat_completion_via_http(messages)

            except requests.exceptions.Timeout:
                if attempt < max_retries - 1:
                    logger.info("Doubao API timeout, retry %d/%d...",
                                attempt + 2, max_retries)
                    time.sleep(5)
                else:
                    raise RuntimeError(
                        f"Doubao API failed after {max_retries} retries (timeout)"
                    )
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"Doubao API request error: {e}")
            except Exception as e:
                raise RuntimeError(f"Doubao API call failed: {e}")

    def chat_completion_with_image(
        self, messages: List[Dict], temperature: float = 0.3,
        max_tokens: int = 1000,
    ) -> str:
        """Call the Doubao multimodal model with text + image messages."""
        if not self.is_available():
            raise RuntimeError("Doubao API Key not configured")
        if not self.model:
            raise RuntimeError("Doubao model not configured (DOUBAO_MODEL)")

        max_retries = 3
        for attempt in range(max_retries):
            try:
                return self._chat_completion_via_http(
                    messages, model=self.model,
                    temperature=temperature, max_tokens=max_tokens,
                )
            except requests.exceptions.Timeout:
                if attempt < max_retries - 1:
                    logger.info("Doubao vision API timeout, retry %d/%d...",
                                attempt + 2, max_retries)
                    time.sleep(5)
                else:
                    raise RuntimeError(
                        f"Doubao vision API failed after {max_retries} "
                        f"retries (timeout)"
                    )
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"Doubao vision API request error: {e}")

    def supports_vision(self) -> bool:
        """Probe whether DOUBAO_MODEL actually accepts image input.

        is_available() only verifies the API key is configured; when
        DOUBAO_MODEL is a text-only model, image requests would fail only
        at evaluation time. Probe with a tiny real image instead, caching
        the result for 60 seconds.
        """
        cached = getattr(self, "_vision_probe", None)
        if cached and time.time() - cached[1] < 60.0:
            return cached[0]

        # Generate a 64x64 solid-color probe image with Pillow
        # (some models reject images that are too small)
        try:
            from PIL import Image
            buffer = io.BytesIO()
            Image.new("RGB", (64, 64), (128, 128, 128)).save(
                buffer, format="PNG"
            )
            pixel_b64 = base64.b64encode(buffer.getvalue()).decode()
        except ImportError:
            return True  # Without Pillow skip probing; real evaluation will verify
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "vision probe"},
            {"type": "image_url",
             "image_url": {"url": f"data:image/png;base64,{pixel_b64}"}},
        ]}]
        try:
            self._chat_completion_via_http(
                messages, max_tokens=1,
            )
            supported = True
        except (RuntimeError, requests.exceptions.RequestException) as e:
            supported = False
            logger.warning(
                "DOUBAO_MODEL '%s' vision probe failed, vision unavailable: %s",
                self.model, str(e)[:200],
            )
        self._vision_probe = (supported, time.time())
        return supported


# ------------------------------------------------------------------ #
#  DeepSeek client                                                     #
# ------------------------------------------------------------------ #

class DeepSeekClient(BaseLLMClient):
    """DeepSeek API client."""

    def __init__(self):
        self.api_key = LLM_CONFIG.deepseek_api_key
        self.api_url = LLM_CONFIG.deepseek_api_url
        self.model = LLM_CONFIG.deepseek_model

    def is_available(self) -> bool:
        return bool(self.api_key)

    def chat_completion(self, messages: List[Dict]) -> str:
        """Call DeepSeek API with retry on timeout."""
        if not self.is_available():
            raise RuntimeError("DeepSeek API Key not configured")

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        data = {"model": self.model, "messages": messages}

        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = requests.post(
                    f"{self.api_url}/chat/completions",
                    headers=headers, json=data, timeout=60,
                )
                response.raise_for_status()
                result = response.json()
                return result["choices"][0]["message"]["content"]

            except requests.exceptions.Timeout:
                if attempt < max_retries - 1:
                    logger.info("DeepSeek API timeout, retry %d/%d...",
                                attempt + 2, max_retries)
                    time.sleep(5)
                else:
                    raise RuntimeError(
                        f"DeepSeek API failed after {max_retries} retries (timeout)"
                    )
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"DeepSeek API request error: {e}")


# ------------------------------------------------------------------ #
#  LM Studio client                                                    #
# ------------------------------------------------------------------ #

class LMStudioClient(BaseLLMClient):
    """LM Studio local model client."""

    # LM Studio may transiently reject requests with 400 under concurrency /
    # load spikes (context/KV cache saturation, model reload windows); retries
    # with backoff avoid misjudging transient failures as low image quality;
    # the final error keeps the server response body for root-cause diagnosis
    _MAX_RETRIES = 2
    _RETRY_BACKOFF = (3.0, 8.0)

    def __init__(self):
        self.api_url = self._normalize_api_url(LLM_CONFIG.lmstudio_api_url)
        self.model = LLM_CONFIG.lmstudio_model

    @staticmethod
    def _normalize_api_url(api_url: str) -> str:
        """Ensure the OpenAI-compatible /v1 suffix is present."""
        url = (api_url or "").rstrip("/")
        if url and not url.endswith("/v1"):
            logger.info("LMSTUDIO_API_URL missing /v1 suffix, auto-appending")
            url = f"{url}/v1"
        return url

    @staticmethod
    def _extract_choice(result: Dict) -> str:
        """Extract message content from an OpenAI-style response payload."""
        try:
            return result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            error = result.get("error", result) if isinstance(result, dict) else result
            raise RuntimeError(
                f"LM Studio returned unexpected response "
                f"(loaded model may not support this request): "
                f"{str(error)[:300]}"
            )

    def is_available(self) -> bool:
        try:
            response = requests.get(f"{self.api_url}/models", timeout=5)
            return response.status_code == 200
        except requests.exceptions.RequestException:
            return False

    @staticmethod
    def _is_transient_error(
        e: requests.exceptions.RequestException, body: str,
    ) -> bool:
        """Whether a request failure is worth retrying."""
        if isinstance(e, requests.exceptions.Timeout):
            return True
        if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
            status = e.response.status_code
            if status in (429, 500, 502, 503, 504):
                return True
            # A local-service 400 is usually a transient rejection (context saturation / model reload); retrying often succeeds
            body_lower = body.lower()
            if status == 400 and any(
                kw in body_lower for kw in ("context", "long", "slot", "loaded")
            ):
                return True
        return False

    def _chat_completion(self, data: Dict, timeout: int) -> str:
        """POST /chat/completions with transient-failure retry.

        Returns the assistant message content. On final failure raises
        RuntimeError including the server response body (when present)
        so the actual rejection reason stays visible in logs.
        """
        headers = {"Content-Type": "application/json"}
        last_error: Optional[RuntimeError] = None

        for attempt in range(self._MAX_RETRIES + 1):
            try:
                response = requests.post(
                    f"{self.api_url}/chat/completions",
                    headers=headers, json=data, timeout=timeout,
                )
                response.raise_for_status()
                return self._extract_choice(response.json())
            except requests.exceptions.RequestException as e:
                body = ""
                if isinstance(e, requests.exceptions.HTTPError) \
                        and e.response is not None:
                    body = (e.response.text or "")[:300]
                last_error = RuntimeError(
                    f"{e} | response: {body}" if body else f"{e}"
                )
                if self._is_transient_error(e, body) \
                        and attempt < self._MAX_RETRIES:
                    logger.warning(
                        "[LMStudio] Request failed (attempt %d/%d), retrying: %s",
                        attempt + 1, self._MAX_RETRIES + 1, last_error,
                    )
                    time.sleep(self._RETRY_BACKOFF[
                        min(attempt, len(self._RETRY_BACKOFF) - 1)
                    ])
                    continue
                raise last_error

        # Unreachable (still fails after retries are exhausted)
        raise last_error  # pragma: no cover

    def chat_completion(self, messages: List[Dict]) -> str:
        """Call LM Studio text model."""
        if not self.is_available():
            raise RuntimeError("LM Studio service is not running or not reachable")

        return self._chat_completion(
            {"model": self.model, "messages": messages}, timeout=120,
        )

    def chat_completion_with_image(
        self, messages: List[Dict], temperature: float = 0.3,
        max_tokens: int = 1500,
    ) -> str:
        """Call LM Studio vision model with image input."""
        if not self.is_available():
            raise RuntimeError("LM Studio service is not running or not reachable")

        return self._chat_completion(
            {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            timeout=180,
        )


# ------------------------------------------------------------------ #
#  Client factory                                                      #
# ------------------------------------------------------------------ #

class LLMClientFactory:
    """Factory for creating / caching LLM client instances."""

    _clients: Dict[str, BaseLLMClient] = {}

    @classmethod
    def get_client(cls, model_type: str = None) -> BaseLLMClient:
        """
        Get an LLM client by model type.

        Args:
            model_type: 'doubao', 'deepseek', 'lmstudio', or None (default).
        """
        if model_type is None:
            model_type = LLM_CONFIG.default_keyword_model

        if model_type not in cls._clients:
            if model_type == "doubao":
                cls._clients[model_type] = DoubaoClient()
            elif model_type == "deepseek":
                cls._clients[model_type] = DeepSeekClient()
            elif model_type == "lmstudio":
                cls._clients[model_type] = LMStudioClient()
            else:
                raise ValueError(f"Unsupported model type: {model_type}")

        return cls._clients[model_type]

    @classmethod
    def get_available_client(cls) -> BaseLLMClient:
        """Return the first available LLM client (includes local models)."""
        priority_order = ["lmstudio", "doubao", "deepseek"]
        for model_type in priority_order:
            try:
                client = cls.get_client(model_type)
                if client.is_available():
                    logger.info("Using %s model", model_type)
                    return client
            except Exception:
                continue
        raise RuntimeError("No available LLM service, please check configuration")

    @classmethod
    def get_keyword_client(cls) -> BaseLLMClient:
        """Return an LLM client dedicated to keyword expansion (API models only)."""
        default_model = LLM_CONFIG.default_keyword_model

        priority_order = [default_model]
        if default_model != "doubao":
            priority_order.append("doubao")
        if default_model != "deepseek":
            priority_order.append("deepseek")

        for model_type in priority_order:
            try:
                client = cls.get_client(model_type)
                if client.is_available():
                    logger.info("Keyword expansion using %s model", model_type)
                    return client
            except Exception:
                continue

        raise RuntimeError(
            "No available API LLM service, please configure DOUBAO_API_KEY "
            "or DEEPSEEK_API_KEY"
        )

    @classmethod
    def get_evaluation_client(cls) -> BaseLLMClient:
        """Return the client for image evaluation.

        DEFAULT_EVALUATION_MODEL picks the preferred model (lmstudio =
        local model, doubao = external multimodal model); when the
        preferred one is unavailable it auto-falls back to the other
        vision model. Raises only when both are unavailable.
        """
        preferred = LLM_CONFIG.default_evaluation_model
        order = [preferred] + [
            m for m in ("lmstudio", "doubao") if m != preferred
        ]

        for model_type in order:
            try:
                client = cls.get_client(model_type)
                if client.is_available() and hasattr(
                    client, "chat_completion_with_image"
                ):
                    # External clients' is_available() only checks the API
                    # key, so additionally verify the configured model
                    # really accepts image input
                    supports_vision = getattr(client, "supports_vision", None)
                    if supports_vision is not None and not supports_vision():
                        continue
                    if model_type != preferred:
                        logger.warning(
                            "Preferred evaluation model '%s' unavailable, "
                            "falling back to '%s'", preferred, model_type,
                        )
                    logger.info(
                        "Image evaluation using %s model", model_type,
                    )
                    return client
            except Exception:
                continue

        raise RuntimeError(
            "No vision-capable model available for image evaluation, "
            "please start LM Studio with a vision model or configure "
            "DOUBAO_API_KEY with a multimodal model"
        )

    @classmethod
    def get_vision_client(cls) -> BaseLLMClient:
        """Return a vision-capable client (honours DEFAULT_EVALUATION_MODEL order)."""
        preferred = LLM_CONFIG.default_evaluation_model
        order = [preferred] + [
            m for m in ("lmstudio", "doubao") if m != preferred
        ]
        for model_type in order:
            try:
                client = cls.get_client(model_type)
                if client.is_available() and hasattr(
                    client, "chat_completion_with_image"
                ):
                    logger.info("Vision tasks using %s model", model_type)
                    return client
            except Exception:
                continue

        raise RuntimeError(
            "No vision-capable LLM available, please start LM Studio with a "
            "vision model or configure DOUBAO_API_KEY with a multimodal model"
        )


# ------------------------------------------------------------------ #
#  Model router                                                        #
# ------------------------------------------------------------------ #

class ModelRouter:
    """
    Routes LLM tasks to suitable models based on capabilities.

    - Vision tasks (reference-image analysis): multimodal models only.
    - Document parsing: multimodal models only when images are involved,
      any available model otherwise.
    - Keyword expansion: available API text models expand independently
      (local models are excluded on purpose).
    """

    # model_type -> (supports_text, supports_vision)
    CAPABILITIES = {
        "doubao": (True, True),     # Multimodal model, handles both text and images
        "deepseek": (True, False),  # Text-only model, language text only
        "lmstudio": (True, True),   # Local model, loads a vision model by default
    }
    ALL_MODEL_TYPES = ("doubao", "deepseek", "lmstudio")
    _AVAILABILITY_TTL = 30.0  # seconds, avoids frequent probing of local services

    def __init__(self, factory=LLMClientFactory):
        self._factory = factory
        self._availability_cache: Dict[str, Tuple[bool, float]] = {}

    def _is_available(self, model_type: str) -> bool:
        """Check client availability with a short-lived cache."""
        cached = self._availability_cache.get(model_type)
        now = time.time()
        if cached and now - cached[1] < self._AVAILABILITY_TTL:
            return cached[0]
        try:
            client = self._factory.get_client(model_type)
            available = bool(client.is_available())
        except Exception:
            available = False
        self._availability_cache[model_type] = (available, now)
        return available

    def _available_clients(
        self, require_vision: bool = False, api_only: bool = False,
    ) -> List[BaseLLMClient]:
        """Return all available clients matching the capability need."""
        clients = []
        for model_type in self.ALL_MODEL_TYPES:
            if api_only and model_type == "lmstudio":
                continue
            supports_text, supports_vision = self.CAPABILITIES[model_type]
            if require_vision and not supports_vision:
                continue
            if not supports_text:
                continue
            if self._is_available(model_type):
                clients.append(self._factory.get_client(model_type))
        return clients

    def route_vision(self) -> List[BaseLLMClient]:
        """All available multimodal clients (image analysis)."""
        return self._available_clients(require_vision=True)

    def route_text(self) -> List[BaseLLMClient]:
        """All available text clients."""
        return self._available_clients(require_vision=False)

    def route_document_parsing(self, has_images: bool) -> BaseLLMClient:
        """
        Pick a client for document parsing.

        Documents with images must be parsed by a multimodal model;
        text-only documents can use any available model.
        """
        candidates = (
            self.route_vision() if has_images else self.route_text()
        )
        if not candidates:
            requirement = (
                "multimodal (start LM Studio with a vision model or "
                "configure a multimodal Doubao model)"
                if has_images else "any LLM service"
            )
            raise RuntimeError(f"No available {requirement}, please check config")
        logger.info(
            "Document parsing routed to %s (has_images=%s)",
            candidates[0].__class__.__name__, has_images,
        )
        return candidates[0]

    def route_keyword_expansion(self) -> List[BaseLLMClient]:
        """API text models only; each expands keywords independently.

        Local models (lmstudio) are excluded: they follow instructions
        poorly (e.g. ignoring the keyword-count limit) and slow down the
        expansion cycle.
        """
        return self._available_clients(api_only=True)


# Global router singleton
model_router = ModelRouter()


# ------------------------------------------------------------------ #
#  Keyword expander                                                    #
# ------------------------------------------------------------------ #

class KeywordExpander:
    """Expands search keywords using an LLM."""

    def __init__(self, llm_client: BaseLLMClient = None):
        self.llm_client = llm_client or LLMClientFactory.get_keyword_client()

    def expand_keywords(
        self, original_keywords: List[str], context: str = "",
        num_keywords: int = 5, parallel: bool = False,
    ) -> List[str]:
        """
        Expand keywords via LLM.

        Args:
            original_keywords: Seed keywords.
            context: Additional context (e.g. requirement description).
            num_keywords: Number of new keywords to generate per model.
            parallel: When True, the router selects all available text
                models and each expands independently; results are merged.

        Returns:
            Merged list of original + expanded keywords. In parallel mode
            the full merged list is returned (caller may cap it).
        """
        if parallel:
            return self._expand_keywords_multi_model(
                original_keywords, context, num_keywords
            )

        prompt = self._build_expansion_prompt(
            original_keywords, context, num_keywords
        )
        response = self.llm_client.generate_text(prompt)
        expanded = parse_keywords_response(response)

        all_keywords = list(set(original_keywords + expanded))
        return all_keywords[: num_keywords + len(original_keywords)]

    def _expand_keywords_multi_model(
        self, original_keywords: List[str], context: str,
        num_keywords: int,
    ) -> List[str]:
        """Let every available API text model expand independently, then merge."""
        clients = model_router.route_keyword_expansion()
        if not clients:
            raise RuntimeError("No available LLM for keyword expansion")

        prompt = self._build_expansion_prompt(
            original_keywords, context, num_keywords
        )

        merged: List[str] = []
        seen = {kw.lower() for kw in original_keywords}
        succeeded = 0

        for client in clients:
            try:
                response = client.generate_text(prompt)
                expanded = parse_keywords_response(response)
                new_kws = [
                    kw for kw in expanded
                    if kw.lower() not in seen
                ]
                for kw in new_kws:
                    seen.add(kw.lower())
                merged.extend(new_kws)
                succeeded += 1
                logger.info(
                    "Keyword expansion [%s]: +%d keywords",
                    client.__class__.__name__, len(new_kws),
                )
            except Exception as e:
                logger.warning(
                    "Keyword expansion failed for %s: %s",
                    client.__class__.__name__, e,
                )

        if succeeded == 0:
            raise RuntimeError("All keyword expansion models failed")

        logger.info(
            "Multi-model expansion: %d model(s), %d unique new keywords",
            succeeded, len(merged),
        )
        return list(original_keywords) + merged

    def _build_expansion_prompt(
        self, keywords: List[str], context: str, num_keywords: int,
    ) -> str:
        """Construct the LLM prompt for keyword expansion."""
        keywords_str = ", ".join(keywords)
        context_text = context if context else "No special requirements"

        return prompt_manager.render(
            "keyword_expansion",
            num_keywords=num_keywords,
            keywords_str=keywords_str,
            context_text=context_text,
        )


# ------------------------------------------------------------------ #
#  Image evaluator (LLM-powered)                                       #
# ------------------------------------------------------------------ #

class ImageEvaluator:
    """Evaluate image quality using a vision-capable LLM."""

    def __init__(self, llm_client: BaseLLMClient = None):
        self.llm_client = (
            llm_client or LLMClientFactory.get_evaluation_client()
        )

    def _resize_image(self, image_path: str, max_pixels: int = 1800) -> bytes:
        """Resize image to fit within max_pixels (long side)."""
        try:
            from PIL import Image
        except ImportError:
            raise ImportError(
                "Pillow is required for image processing. "
                "Install: pip install Pillow"
            )

        with Image.open(image_path) as img:
            width, height = img.size
            if max(width, height) <= max_pixels:
                with open(image_path, "rb") as f:
                    return f.read()

            ratio = max_pixels / max(width, height)
            new_width = int(width * ratio)
            new_height = int(height * ratio)
            resized = img.resize(
                (new_width, new_height), Image.Resampling.LANCZOS
            )
            buffer = io.BytesIO()
            resized.save(buffer, format=img.format or "JPEG", quality=85)
            return buffer.getvalue()

    def _image_to_base64(self, image_path: str, max_pixels: int = 0) -> str:
        """Convert image to base64, optionally resizing first."""
        if max_pixels > 0:
            image_data = self._resize_image(image_path, max_pixels)
        else:
            with open(image_path, "rb") as f:
                image_data = f.read()
        return base64.b64encode(image_data).decode("utf-8")

    @staticmethod
    def _get_image_media_type(image_path: str) -> str:
        """Determine MIME type from file extension."""
        ext = Path(image_path).suffix.lower()
        media_types = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif",
            ".webp": "image/webp", ".bmp": "image/bmp",
        }
        return media_types.get(ext, "image/jpeg")

    def evaluate_image(
        self, image_path: str, search_keyword: str = "",
        category: str = "", criteria: Dict = None,
        reference_images: List[str] = None,
    ) -> Dict:
        """
        Evaluate a single image using the LLM.

        Args:
            image_path: Path to the image file.
            search_keyword: The search keyword used to find this image.
            category: Category label for the image.
            criteria: Optional custom evaluation criteria.
            reference_images: Human-approved reference images used as
                few-shot positive anchors (vision path only).

        Returns:
            Dict with evaluation scores and comments.
        """
        file_path = Path(image_path)
        if not file_path.exists():
            return self._default_evaluation("Image file does not exist")

        file_size = file_path.stat().st_size

        # criteria is passed into the evaluation prompt as the requirement-understanding review standard (string)
        requirement = criteria if isinstance(criteria, str) else ""

        if hasattr(self.llm_client, "chat_completion_with_image"):
            return self._evaluate_with_vision(
                image_path, search_keyword, file_size, category, requirement,
                reference_images=reference_images,
            )
        else:
            return self._evaluate_with_text(
                file_path.name, file_size, search_keyword, category, requirement
            )

    def _evaluate_with_vision(
        self, image_path: str, search_keyword: str,
        file_size: int, category: str = "", requirement: str = "",
        reference_images: List[str] = None,
    ) -> Dict:
        """Evaluate image using a vision-capable model."""
        try:
            from PIL import Image
            with Image.open(image_path) as img:
                original_size = img.size

            max_pixels = CONFIG.eval_max_pixels
            image_base64 = self._image_to_base64(image_path, max_pixels)
            media_type = self._get_image_media_type(image_path)
            filename = Path(image_path).name

            if max_pixels > 0 and max(original_size) > max_pixels:
                ratio = max_pixels / max(original_size)
                new_size = (
                    int(original_size[0] * ratio),
                    int(original_size[1] * ratio),
                )
                size_info = (
                    f"Original: {original_size[0]}x{original_size[1]}, "
                    f"Resized: {new_size[0]}x{new_size[1]}"
                )
            else:
                size_info = (
                    f"Image size: {original_size[0]}x{original_size[1]} (no resize)"
                )

            category_info = (
                f"\nCategory: {category}" if category else "\nCategory: unspecified"
            )
            # Requirement-understanding review standard: lets the model judge whether the image meets the requirement
            requirement_info = (
                f"\nRequirement standard: {requirement}" if requirement else ""
            )

            # Human-approved reference images as positive-sample anchors (few-shot): references first, image under evaluation last
            ref_parts: List[Dict] = []
            ref_note = ""
            for ref_path in (reference_images or []):
                try:
                    ref_b64 = self._image_to_base64(
                        str(ref_path), CONFIG.ref_image_max_pixels,
                    )
                    ref_media = self._get_image_media_type(str(ref_path))
                    ref_parts.append({
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{ref_media};base64,{ref_b64}"
                        },
                    })
                except Exception as e:
                    logger.warning("Skipping reference image %s: %s",
                                   ref_path, e)
            if ref_parts:
                ref_note = (
                    f"\nReference examples: the FIRST {len(ref_parts)} image(s) "
                    f"are human-approved references. The LAST image is the one "
                    f"to evaluate. Images similar to the references in subject, "
                    f"style and quality should score HIGHER on content relevance."
                )

            prompt_text = prompt_manager.render(
                "image_evaluation_vision",
                filename=filename,
                file_size_kb=f"{file_size / 1024:.1f}",
                size_info=size_info,
                search_keyword_display=search_keyword or "unspecified",
                category_info=category_info,
                requirement_info=requirement_info,
                ref_note=ref_note,
                category_label=category or "unspecified",
            )

            content: List[Dict] = [{"type": "text", "text": prompt_text}]
            content.extend(ref_parts)
            content.append({
                "type": "image_url",
                "image_url": {
                    "url": f"data:{media_type};base64,{image_base64}"
                },
            })

            messages = [{"role": "user", "content": content}]

            response = self.llm_client.chat_completion_with_image(
                messages, temperature=0.3,
                max_tokens=CONFIG.eval_max_tokens,
            )
            return parse_evaluation_response(response)

        except Exception as e:
            logger.warning("Vision evaluation failed: %s", e)
            return self._default_evaluation(f"Vision evaluation failed: {e}")

    def _evaluate_with_text(
        self, filename: str, file_size: int,
        search_keyword: str, category: str = "", requirement: str = "",
    ) -> Dict:
        """Evaluate using a text-only model (based on file metadata)."""
        category_info = (
            f"\nCategory: {category}" if category else "\nCategory: unspecified"
        )
        requirement_info = (
            f"\nRequirement standard: {requirement}" if requirement else ""
        )
        prompt = prompt_manager.render(
            "image_evaluation_text",
            filename=filename,
            file_size_kb=f"{file_size / 1024:.1f}",
            search_keyword_display=search_keyword or "unspecified",
            category_info=category_info,
            requirement_info=requirement_info,
            category_label=category or "unspecified",
        )
        response = self.llm_client.generate_text(prompt)
        return parse_evaluation_response(response)

    @staticmethod
    def _default_evaluation(reason: str = "") -> Dict:
        """Return a neutral default evaluation."""
        return {
            "technical_score": 5.0,
            "relevance_score": 5.0,
            "aesthetic_score": 5.0,
            "utility_score": 5.0,
            "overall_score": 5.0,
            "comments": reason or "Default evaluation",
            "image_content": "Unable to identify",
        }


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def expand_keywords(
    keywords: List[str], context: str = "",
    num_keywords: int = 5, model_type: str = None,
) -> List[str]:
    """Convenience function to expand keywords."""
    client = (
        LLMClientFactory.get_client(model_type)
        if model_type
        else LLMClientFactory.get_available_client()
    )
    expander = KeywordExpander(client)
    return expander.expand_keywords(keywords, context, num_keywords)


def evaluate_image(
    image_path: str, criteria: Dict = None, model_type: str = None,
) -> Dict:
    """Convenience function to evaluate a single image."""
    client = (
        LLMClientFactory.get_client(model_type)
        if model_type
        else LLMClientFactory.get_available_client()
    )
    evaluator = ImageEvaluator(client)
    return evaluator.evaluate_image(image_path, criteria=criteria)
