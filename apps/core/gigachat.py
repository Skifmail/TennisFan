"""Универсальный клиент GigaChat (Сбер) для автозаполнения кортов и ИИ-функций сайта."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any

import requests
from django.conf import settings
from loguru import logger

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _normalize_chat_completions_url(raw_url: str) -> str:
    """Нормализовать базовый URL OpenAI-совместимого API к ``.../chat/completions``."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return "https://api.giga.chat/v1/chat/completions"
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    if cleaned in ("https://api.aistudio.giga.chat", "https://api.giga.chat"):
        return f"{cleaned}/v1/chat/completions"
    return cleaned


class GigaChatError(RuntimeError):
    """Ошибка взаимодействия с GigaChat API."""


class GigaChatClient:
    """Потокобезопасный клиент GigaChat с кэшированием OAuth-токена."""

    _token_lock = threading.Lock()
    _cached_tokens: dict[tuple[str, str], tuple[str, float]] = {}

    def __init__(
        self,
        *,
        auth_key: str | None = None,
        api_key: str | None = None,
        scope: str | None = None,
        model: str | None = None,
        oauth_url: str | None = None,
        api_url: str | None = None,
        verify: bool | str | None = None,
        timeout: int = 45,
    ) -> None:
        self.auth_key = (
            auth_key
            if auth_key is not None
            else str(getattr(settings, "GIGACHAT_AUTH_KEY", "") or "")
        ).strip()
        self.api_key = (
            api_key
            if api_key is not None
            else str(getattr(settings, "GIGACHAT_API_KEY", "") or "")
        ).strip()
        self.scope = (
            scope
            if scope is not None
            else str(getattr(settings, "GIGACHAT_SCOPE", "GIGACHAT_API_PERS") or "")
        ).strip() or "GIGACHAT_API_PERS"
        use_aistudio_defaults = bool(self.api_key and not self.auth_key)
        configured_model = str(getattr(settings, "GIGACHAT_MODEL", "") or "").strip()
        if model is not None:
            self.model = model.strip()
        elif use_aistudio_defaults and (
            not configured_model or configured_model == "GigaChat"
        ):
            self.model = "GigaChat-4-37B-A4B"
        else:
            self.model = configured_model or "GigaChat"
        self.oauth_url = (
            oauth_url
            if oauth_url is not None
            else str(
                getattr(
                    settings,
                    "GIGACHAT_OAUTH_URL",
                    "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                )
            )
        ).strip()
        configured_url = str(getattr(settings, "GIGACHAT_API_URL", "") or "").strip()
        if api_url is not None:
            raw_api_url = api_url.strip()
        elif use_aistudio_defaults and (
            not configured_url
            or configured_url == "https://api.giga.chat/v1/chat/completions"
        ):
            raw_api_url = "https://api.aistudio.giga.chat/v1/chat/completions"
        else:
            raw_api_url = configured_url or "https://api.giga.chat/v1/chat/completions"
        self.api_url = _normalize_chat_completions_url(raw_api_url)
        if verify is not None:
            self.verify: bool | str = verify
        elif (
            "aistudio.giga.chat" in self.api_url
            and "aistudio.giga.chat" not in configured_url
        ):
            ca_bundle = str(getattr(settings, "GIGACHAT_CA_BUNDLE", "") or "").strip()
            self.verify = ca_bundle or True
        else:
            self.verify = getattr(settings, "GIGACHAT_VERIFY_SSL", False)
        self.timeout = timeout

    @property
    def is_configured(self) -> bool:
        """True, если задан ключ авторизации GigaChat или прямой Bearer API-ключ."""
        return bool(self.auth_key or self.api_key)

    @classmethod
    def clear_token_cache(cls) -> None:
        """Сбросить кэш OAuth-токенов (используется в тестах и при смене ключа)."""
        with cls._token_lock:
            cls._cached_tokens.clear()

    def _get_access_token(self, *, force_refresh: bool = False) -> str:
        """Получить действующий Bearer-токен через OAuth2 endpoint Сбера."""
        if not self.auth_key:
            raise GigaChatError("GIGACHAT_AUTH_KEY не настроен.")

        cache_key = (self.auth_key, self.scope)
        now = time.time()
        with self._token_lock:
            if not force_refresh and cache_key in self._cached_tokens:
                token, expires_at = self._cached_tokens[cache_key]
                if now < expires_at - 60:
                    return token

            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "RqUID": str(uuid.uuid4()),
                "Authorization": f"Basic {self.auth_key}",
            }
            try:
                resp = requests.post(
                    self.oauth_url,
                    headers=headers,
                    data={"scope": self.scope},
                    timeout=min(self.timeout, 20),
                    verify=self.verify,
                )
            except requests.RequestException as exc:
                raise GigaChatError(f"Сбой запроса OAuth GigaChat: {exc}") from exc

            if resp.status_code != 200:
                raise GigaChatError(
                    f"GigaChat OAuth HTTP {resp.status_code}: {resp.text[:300]}"
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise GigaChatError("GigaChat OAuth вернул невалидный JSON.") from exc

            token = str(payload.get("access_token") or "").strip()
            if not token:
                raise GigaChatError("GigaChat OAuth не вернул access_token.")

            raw_expires = payload.get("expires_at")
            if isinstance(raw_expires, (int, float)) and raw_expires > 10_000_000_000:
                expires_at = float(raw_expires) / 1000.0
            elif isinstance(raw_expires, (int, float)) and raw_expires > 0:
                expires_at = float(raw_expires)
            else:
                expires_at = now + 25 * 60

            self._cached_tokens[cache_key] = (token, expires_at)
            return token

    def _get_bearer_token(self, *, force_refresh: bool = False) -> str:
        """Вернуть Bearer-токен: прямой api_key (Cloud.ru) или OAuth-токен GigaChat."""
        if self.api_key and not self.auth_key:
            return self.api_key
        return self._get_access_token(force_refresh=force_refresh)

    def _post_chat_with_retries(
        self,
        *,
        headers: dict[str, str],
        body: dict[str, Any],
        max_retries: int = 2,
    ) -> requests.Response:
        """Отправить запрос к chat/completions с повтором при 429 (лимит 25 req/мин в AI Studio)."""
        resp = requests.post(
            self.api_url,
            headers=headers,
            json=body,
            timeout=self.timeout,
            verify=self.verify,
        )
        attempt = 0
        while resp.status_code in (429, 503) and attempt < max_retries:
            attempt += 1
            retry_after_raw = (resp.headers.get("Retry-After") or "").strip()
            try:
                delay = max(1.0, min(65.0, float(retry_after_raw)))
            except ValueError:
                delay = 15.0 * attempt
            logger.info(
                "GigaChat HTTP {}, ожидание {:.1f}с перед повтором {}/{}",
                resp.status_code,
                delay,
                attempt,
                max_retries,
            )
            time.sleep(delay)
            resp = requests.post(
                self.api_url,
                headers=headers,
                json=body,
                timeout=self.timeout,
                verify=self.verify,
            )
        return resp

    def chat_completion(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 1500,
    ) -> str:
        """Выполнить запрос к chat/completions и вернуть текст ответа ассистента."""
        token = self._get_bearer_token()
        body: dict[str, Any] = {
            "model": (model or self.model),
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }

        try:
            resp = self._post_chat_with_retries(headers=headers, body=body)
            if resp.status_code == 401 and self.auth_key:
                token = self._get_access_token(force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = self._post_chat_with_retries(headers=headers, body=body)
        except requests.RequestException as exc:
            raise GigaChatError(f"Сбой запроса GigaChat API: {exc}") from exc

        if resp.status_code != 200:
            raise GigaChatError(
                f"GigaChat API HTTP {resp.status_code}: {resp.text[:300]}"
            )

        try:
            data = resp.json()
            choices = data.get("choices") or []
            content = str(choices[0]["message"]["content"]).strip()
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise GigaChatError(
                f"Некорректный формат ответа GigaChat: {resp.text[:300]}"
            ) from exc

        return content

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        temperature: float = 0.15,
        max_tokens: int = 1500,
    ) -> dict[str, Any]:
        """Запросить структурированный JSON-объект у GigaChat."""
        raw = self.chat_completion(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return extract_json_object(raw)


def extract_json_object(raw: str) -> dict[str, Any]:
    """Извлечь JSON-объект из текста ответа LLM (включая markdown-блоки)."""
    text = (raw or "").strip()
    if not text:
        raise GigaChatError("GigaChat вернул пустой ответ.")

    fence_match = _JSON_FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError as exc:
            logger.debug("Не удалось разобрать JSON из ответа GigaChat: {}", exc)

    raise GigaChatError(f"GigaChat не вернул валидный JSON-объект: {text[:250]}")
