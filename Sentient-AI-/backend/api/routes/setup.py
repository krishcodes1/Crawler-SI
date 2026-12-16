"""Serves the /setup wizard API: setup status, the first owner account,
provider listing/test/save, Telegram token test/save/clear, secret clearing,
the open-registration switch and marking setup complete.

Why it exists: A native install has no .env to edit, so the wizard writes
provider keys and the bot token into the installation record through these
endpoints; this module is where each secret is validated against its provider,
scrubbed out of error messages, refused when the environment already supplies
it, and rate-limited per admin.

Connects to: services/installation (encrypted settings), the provider
classes in services/agent/providers.py (live key tests), the Telegram Bot
API (token test), the Claude API (the one-key screen's two-step check),
services/capabilities/macos.py (the Mac permission checks) and the audit log.
Used by: the web app's first-run wizard and Settings page; main.py mounts
the router.

First-run setup: the owner account, the Claude key (POST /claude-key: the
key itself, then one 1-token completion, so the wizard moves on only once
a real answer came back), the Mac permissions screen (GET /mac, POST
/mac/{name}, POST /restart), finish. Telegram and the any-provider form are
Settings' now; their routes stay.

A native install has no .env to edit, so the /setup wizard writes the
same settings into the installation record instead (services.installation,
where the environment still wins). Everything here except the status
probe and the owner step needs an admin; the owner step itself works only
while the users table is empty, so it cannot be used to mint a second
admin later.

Secrets travel in one direction only. Provider keys and the bot token
arrive in request bodies and are stored encrypted; no response, log line
or error message carries them back. Errors from the outside world are
reduced to a status or an exception type, and a provider message that
happens to quote the key is scrubbed before it is returned. A secret the
environment already provides cannot be replaced here (409): the
environment always wins, so a stored copy would never be used.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Optional

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes._deps import installation_service, require_admin
from api.routes.auth import (
    RegisterRequest,
    UserResponse,
    create_account,
    lock_installation_row,
)
from core.config import LLM_PROVIDERS, PROVIDER_KEY_FIELDS, settings
from core.database import get_db
from core.security import create_access_token
from core.validation import MODEL_ID_RULES, is_valid_model_id
from models.audit import AuditStatus
from models.user import User
from services import capabilities
from services.agent import providers as llm_providers
from services.agent.providers import ProviderError
from services.audit import append_audit_log, append_auth_event
from services.auth import get_current_user
from services.capabilities import macos
from services.capabilities.computer_control import (
    ACCESSIBILITY_SETTINGS_URL,
    accessibility_prompt,
    accessibility_trusted,
)
from services.capabilities.text_autopilot import FULL_DISK_ACCESS_URL
from services.installation import UNREADABLE_KEYS_MESSAGE, RegistrationLocked

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/setup", tags=["setup"])

# Suggested model ids per provider, best default first. The wizard offers
# these as choices; any id the provider accepts still works, because the
# save path runs a real completion against it before storing anything.
#
# Every suggestion is a current, tool-calling, image-reading model with a
# list price in services/usage/pricing.py (tests enforce the price), so the
# cost line never reads "unknown" for a model the wizard picked. Checked
# 2026-09-24 against the vendors' model pages:
# - gemini: Google's picks for new projects are 3.5 Flash-Lite and 3.8
#   Flash; 3.1 Flash-Lite is the cheapest. The 2.5 models are now limited
#   to accounts that already used them, so a new key cannot reach them
#   (https://ai.google.dev/gemini-api/docs/models).
# - anthropic: Sonnet 5 is the balanced model, Haiku 4.5 the cheapest
#   (https://platform.claude.com/docs/en/about-claude/models/overview).
# - openai: GPT-6 Luna is OpenAI's cheapest current model; GPT-5.4 nano
#   and GPT-5.6 Luna are low-cost GPT-5 models with no shutdown date
#   (https://developers.openai.com/api/docs/models,
#   https://developers.openai.com/api/docs/deprecations). GPT-6 Astra is
#   left out on purpose: it cannot call tools over Chat Completions.
SUGGESTED_MODELS: dict[str, list[str]] = {
    # 3.8 Flash first: on 2026-11-17 3.5 Flash-Lite gave up on browser and
    # computer tasks after one look ("I cannot book..."), and the wizard
    # preselects the first id. 2.5 Flash is refused for new API keys ("no longer available to new
    # users"), so it is not offered. Each id here has a price in
    # services/usage/pricing.py.
    "gemini": ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    "anthropic": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
    "openai": ["gpt-6-luna", "gpt-5.4-nano", "gpt-5.6-luna"],
    "grok": ["grok-4.3"],
    "deepseek": ["deepseek-flash"],
    "groq": ["openai/gpt-oss-120b"],
    "mistral": ["mistral-large-latest"],
    "ollama": ["llama3.2"],
}

# BotFather tokens: numeric bot id, colon, 35-ish url-safe characters.
# [0-9] rather than \d, which also matches non-ASCII digits.
_TELEGRAM_TOKEN_RE = re.compile(r"^[0-9]{1,20}:[A-Za-z0-9_-]{30,64}$")
_ENV_MANAGED = "Provided by server configuration; remove it from .env to manage it here."
_MAX_API_KEY_LENGTH = 512
# Starlette renamed the 422 constant; the number is stable across versions.
_UNPROCESSABLE = 422

_PROVIDER_TEST_TIMEOUT_S = 30
_TELEGRAM_TIMEOUT_S = 10
_TELEGRAM_API = "https://api.telegram.org"

# ── rate limit for the calls that reach a third party ─────────────────────
#
# A test sends a real request with a real key, so an unthrottled endpoint
# would let a stolen admin session probe keys or burn credit. The save
# routes run the same test, so they count against the same bucket; one
# wizard pass (test, then save) uses two of the five.
_RATE_LIMIT = 5
_RATE_WINDOW_S = 60.0
_rate_buckets: dict[str, deque[float]] = {}


def _reset_rate_limits() -> None:
    """Forget every bucket (tests)."""
    _rate_buckets.clear()


def _check_rate_limit(kind: str, user_id: Any) -> None:
    now = time.monotonic()
    bucket = _rate_buckets.setdefault(f"{kind}:{user_id}", deque())
    while bucket and now - bucket[0] >= _RATE_WINDOW_S:
        bucket.popleft()
    if len(bucket) >= _RATE_LIMIT:
        retry_after = int(_RATE_WINDOW_S - (now - bucket[0])) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many attempts. Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )
    bucket.append(now)


# ── request bodies ────────────────────────────────────────────────────────
#
# Secret fields are plain `str` with no declared constraints on purpose: a
# pydantic constraint failure echoes the offending input in the 422 body,
# which for these fields is the secret. They are checked by hand below.


class ProviderChoice(BaseModel):
    provider: str = Field(max_length=32)
    model: str = Field(max_length=128)
    api_key: Optional[str] = None


class ModelListRequest(BaseModel):
    provider: str = Field(max_length=32)
    # A key typed into the setup form but not saved yet (admins only).
    api_key: Optional[str] = None


class TelegramTokenBody(BaseModel):
    token: str


class CompleteBody(BaseModel):
    allow_registration: bool = False


class RegistrationBody(BaseModel):
    # Strict: opening sign-up must be a real boolean, not "yes" or 1.
    allow_registration: StrictBool


def _validated_choice(body: ProviderChoice) -> tuple[str, str, Optional[str]]:
    provider = body.provider.strip().lower()
    if provider not in LLM_PROVIDERS:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"Unknown provider. Choose one of: {', '.join(sorted(LLM_PROVIDERS))}",
        )
    model = body.model.strip()
    # Same rule auth.update_settings applies to a per-user model choice.
    if not is_valid_model_id(model):
        raise HTTPException(status_code=_UNPROCESSABLE, detail=MODEL_ID_RULES)
    return provider, model, _validated_key(body.api_key)


def _validated_key(raw: Optional[str]) -> Optional[str]:
    api_key = (raw or "").strip() or None
    if api_key is not None and (
        len(api_key) > _MAX_API_KEY_LENGTH
        or not api_key.isascii()
        or not api_key.isprintable()
        or " " in api_key
    ):
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail="That API key is not in a recognisable format.",
        )
    return api_key


def _validated_telegram_token(body: TelegramTokenBody) -> str:
    token = body.token.strip()
    if not _TELEGRAM_TOKEN_RE.fullmatch(token):
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail="That does not look like a bot token. BotFather gives one like 123456:ABC-DEF…",
        )
    return token


def _env_provider_key(provider: str) -> bool:
    """Whether the environment supplies this provider's key (it then wins
    over anything stored, see services.installation)."""
    attr = PROVIDER_KEY_FIELDS.get(provider)
    return bool(attr and (getattr(settings, attr, "") or "").strip())


def _env_telegram_token() -> bool:
    return bool((getattr(settings, "TELEGRAM_BOT_TOKEN", "") or "").strip())


def _refuse_env_managed(env_provides: bool, supplied: Optional[str]) -> None:
    """A secret typed in while the environment provides one is refused:
    storing it would do nothing (the environment wins) while the wizard
    reported success, and testing it would vouch for a key the server will
    never use."""
    if env_provides and supplied:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ENV_MANAGED)


def _scrub(message: str, secret: Optional[str]) -> str:
    """Remove a secret a third party chose to quote back in its error."""
    if secret and len(secret) >= 4 and secret in message:
        return message.replace(secret, "[redacted]")
    return message


# ── provider test ─────────────────────────────────────────────────────────


async def _try_provider(provider: str, model: str, api_key: Optional[str]) -> dict[str, Any]:
    """One tiny no-tools completion: proves the key, the model id and the
    network path in a single round trip, without storing anything."""
    try:
        llm = llm_providers.create_provider(
            provider_name=provider,
            model=model,
            api_key=api_key or None,
            base_url=settings.OLLAMA_BASE_URL,
        )
    except (ValueError, ImportError) as exc:
        return {"ok": False, "error": _scrub(str(exc), api_key)}
    except Exception as exc:
        # A vendor client that refused to construct. Its message can quote
        # the configuration it was handed, key included, so only the type
        # is reported or logged.
        logger.warning(
            "setup_provider_init_failed", provider=provider, error_type=type(exc).__name__
        )
        return {
            "ok": False,
            "error": f"Could not initialise the {provider} provider ({type(exc).__name__}).",
        }
    try:
        resp = await asyncio.wait_for(
            llm.complete([{"role": "user", "content": "Reply with the single word OK."}]),
            timeout=_PROVIDER_TEST_TIMEOUT_S,
        )
        return {"ok": True, "reply": (resp.content or "")[:40]}
    except (ProviderError, asyncio.TimeoutError) as exc:
        message = str(exc) or f"The provider did not answer within {_PROVIDER_TEST_TIMEOUT_S} seconds."
        return {"ok": False, "error": _scrub(message, api_key)}
    except Exception as exc:
        # A vendor SDK error that escaped the provider's own translation.
        # Its message may quote the request (URL, headers), so only the
        # type is reported.
        logger.warning("setup_provider_test_failed", provider=provider, error_type=type(exc).__name__)
        return {"ok": False, "error": f"The provider call failed ({type(exc).__name__})."}
    finally:
        try:
            await llm.aclose()
        except Exception:  # closing must never turn a verdict into a 500
            logger.warning("setup_provider_close_failed", provider=provider)


async def _resolve_key(installation: Any, provider: str, supplied: Optional[str]) -> Optional[str]:
    """The key a test should use: the one just typed, else the configured one
    (environment first, then the stored one). Ollama needs none."""
    if supplied:
        return supplied
    return await installation.llm_api_key(provider)


# ── Telegram test ─────────────────────────────────────────────────────────


async def _telegram_get_me(token: str) -> dict[str, Any]:
    """Ask Telegram who the bot is. The request URL embeds the token, so no
    httpx exception text is ever passed on or logged, only its type."""
    try:
        async with httpx.AsyncClient(timeout=_TELEGRAM_TIMEOUT_S) as client:
            resp = await client.get(f"{_TELEGRAM_API}/bot{token}/getMe")
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"Could not reach Telegram ({type(exc).__name__})."}
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code == 200 and isinstance(data, dict) and data.get("ok"):
        result = data.get("result") or {}
        username = result.get("username") if isinstance(result, dict) else None
        if username:
            return {"ok": True, "bot_username": str(username)}
        return {"ok": False, "error": "Telegram answered without a bot username."}
    if resp.status_code in (401, 404):
        return {"ok": False, "error": "Telegram rejected that token."}
    return {"ok": False, "error": f"Telegram answered with HTTP {resp.status_code}."}


def _poller_running(request: Request) -> bool:
    """Whether a Telegram poller runs now.

    The routes never start or stop it themselves: saving or clearing the
    token fires the installation's change listener (main.wire_services),
    which re-applies the manager with the effective token (an environment
    token still wins) and swallows a start failure after logging its type.
    So by the time the save returns, this reflects the outcome, and a
    poller that could not start shows as not running rather than as a 500
    for a token that was in fact saved and audited."""
    manager = getattr(request.app.state, "telegram_manager", None)
    return bool(manager is not None and manager.is_running)


# ── routes ────────────────────────────────────────────────────────────────


def _mac_full_name() -> str:
    """The Mac account's full name ("Ada Lovelace"), to pre-fill the owner
    step; "" anywhere else (a container's user is no one's name)."""
    if sys.platform != "darwin":
        return ""
    try:
        import pwd

        return (pwd.getpwuid(os.getuid()).pw_gecos or "").split(",")[0].strip()[:255]
    except (ImportError, KeyError):
        return ""


@router.get("/status")
async def setup_status(request: Request) -> dict[str, Any]:
    """Public and cheap: the app asks this before anyone has signed in."""
    installation = installation_service(request)
    has_owner = await installation.has_users()
    # Only while nobody owns this install: the name the owner step offers.
    # Gone for good once the owner exists, so the status is booleans again.
    suggested = {} if has_owner else {"suggested_name": _mac_full_name()}
    return {
        **suggested,
        "needs_setup": await installation.needs_setup(),
        "has_owner": has_owner,
        "provider_configured": await installation.provider_configured(),
        "setup_completed": await installation.setup_completed(),
        # Stored secrets exist that the current ENCRYPTION_KEY cannot open;
        # DELETE /setup/secrets is the way out.
        "secrets_unreadable": await installation.secrets_unreadable(),
        # Whether /auth/register accepts a new account right now, and
        # whether ALLOW_REGISTRATION=false locks it closed (the switch in
        # Settings is then read-only).
        "registration_open": await installation.registration_allowed(),
        "registration_env_locked": installation.registration_env_locked(),
    }


# Serializes owner creation inside this process so two browsers racing
# through step one cannot both see an empty users table.
_owner_lock = asyncio.Lock()


@router.post("/owner")
async def create_owner(body: RegisterRequest, db: AsyncSession = Depends(get_db, scope="function")) -> dict[str, Any]:
    """Create the first account and sign it in. Refused (409) as soon as any
    account exists: after that, accounts come from /auth/register, which the
    owner controls."""
    async with _owner_lock:
        # The asyncio lock covers this process; the row lock covers another
        # worker or replica racing through the same step.
        await lock_installation_row(db)
        existing = (await db.execute(select(User.id).limit(1))).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This install already has an owner. Sign in instead.",
            )
        user = await create_account(
            db,
            email=body.email,
            password=body.password,
            name=body.name,
            endpoint="/api/setup/owner",
        )
        # The owner leaves this step signed in, so the chain records a
        # login exactly as /auth/login would.
        await append_auth_event(
            db,
            user_id=user.id,
            action="login",
            status=AuditStatus.approved,
            endpoint="/api/setup/owner",
        )
        # Committed before the lock is released, so the next request in the
        # queue sees this row and gets its 409.
        await db.commit()

    token = create_access_token(
        data={
            "sub": str(user.id),
            "email": user.email,
            "epoch": user.token_epoch,
            "sst": int(datetime.now(timezone.utc).timestamp()),
        }
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": UserResponse.model_validate(user).model_dump(mode="json"),
    }


@router.get("/providers")
async def list_providers(
    request: Request, _admin: User = Depends(require_admin)
) -> dict[str, Any]:
    installation = installation_service(request)
    stored = await installation.stored_provider_keys()
    providers = []
    for name in LLM_PROVIDERS:
        providers.append(
            {
                "name": name,
                "key_from_env": _env_provider_key(name),
                "key_stored": name in stored,
                "models": list(SUGGESTED_MODELS.get(name, [])),
            }
        )
    provider, model = await installation.llm_defaults()
    return {"providers": providers, "current": {"provider": provider, "model": model}}


# Where each provider lists the models a key can use. SUGGESTED_MODELS is
# only a fallback: any id the provider accepts can be saved, and new
# releases appear here without a code change.
_MODEL_LIST_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "grok": "https://api.x.ai/v1/models",
    "deepseek": "https://api.deepseek.com/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "mistral": "https://api.mistral.ai/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models?limit=1000",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
}
# Ids that cannot chat with tools (pictures, speech, embeddings, moderation,
# legacy completions), which the OpenAI and Gemini lists mix in.
_NON_CHAT_MODEL = re.compile(
    r"embed|tts|whisper|transcri|dall-e|image|imagen|veo|lyria|banana|audio|realtime"
    r"|-live|moderation|aqa|robotics|search-preview|computer-use|deep-research|babbage"
    r"|davinci|ocr|sora|guard|gemma",
    re.IGNORECASE,
)
# OpenAI's list also holds every legacy and fine-tuned id; only its chat
# families can run Crawler's tool calls.
_OPENAI_CHAT_MODEL = re.compile(r"^(gpt-|o\d|chatgpt-)")
_MODEL_LIST_TTL_S = 600.0
# ponytail: per-process cache, keyed by provider and key; fine for one backend.
_model_list_cache: dict[tuple[str, int], tuple[float, list[str]]] = {}


async def _live_models(provider: str, key: Optional[str]) -> Optional[list[str]]:
    """The chat models *key* can use on *provider*, newest-looking first, or
    None when the provider could not be asked (no key, network, refusal)."""
    if provider == "ollama":
        url = f"{llm_providers.ollama_base_url(settings.OLLAMA_BASE_URL)}/api/tags"
        headers: dict[str, str] = {}
    elif key and provider in _MODEL_LIST_URLS:
        url = _MODEL_LIST_URLS[provider]
        if provider == "gemini":
            headers = {"x-goog-api-key": key}
        elif provider == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        else:
            headers = {"Authorization": f"Bearer {key}"}
    else:
        return None
    cache_key = (provider, hash(key))
    cached = _model_list_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _MODEL_LIST_TTL_S:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:
        # The URL and headers carry the key, so only the type is logged.
        logger.info("model_list_failed", provider=provider, error_type=type(exc).__name__)
        return None
    if provider == "ollama":
        ids = [m.get("name", "") for m in body.get("models", [])]
    elif provider == "gemini":
        ids = [
            m.get("name", "").removeprefix("models/")
            for m in body.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
    else:
        ids = [m.get("id", "") for m in body.get("data", [])]
        if provider == "openai":
            ids = [i for i in ids if _OPENAI_CHAT_MODEL.match(i)]
    models = sorted(
        {i for i in ids if i and is_valid_model_id(i) and not _NON_CHAT_MODEL.search(i)},
        reverse=True,
    )
    _model_list_cache[cache_key] = (time.monotonic(), models)
    return models


@router.post("/models")
async def list_models(
    body: ModelListRequest, request: Request, user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """Every chat model *provider* offers this Crawler's key (or, for an
    admin, the key just typed into the setup form), asked of the provider
    itself, so new releases show up without a code change. The suggested
    few when it cannot be asked. Names only: no key is ever returned."""
    name = body.provider.strip().lower()
    if name not in LLM_PROVIDERS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown provider")
    supplied = _validated_key(body.api_key)
    if supplied and not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
    key = await _resolve_key(installation_service(request), name, supplied)
    live = await _live_models(name, key)
    return {"models": live or list(SUGGESTED_MODELS.get(name, [])), "live": bool(live)}


@router.post("/provider/test")
async def test_provider(
    body: ProviderChoice, request: Request, admin: User = Depends(require_admin)
) -> dict[str, Any]:
    installation = installation_service(request)
    provider, model, supplied = _validated_choice(body)
    _refuse_env_managed(_env_provider_key(provider), supplied)
    _check_rate_limit("provider", admin.id)
    key = await _resolve_key(installation, provider, supplied)
    if not key and provider != "ollama":
        return {"ok": False, "error": "Enter an API key."}
    return await _try_provider(provider, model, key)


@router.put("/provider")
async def save_provider(
    body: ProviderChoice, request: Request, admin: User = Depends(require_admin)
) -> dict[str, bool]:
    """Test first, store only on success: a key that cannot answer one
    prompt would otherwise become the default every chat fails against."""
    installation = installation_service(request)
    provider, model, supplied = _validated_choice(body)
    _refuse_env_managed(_env_provider_key(provider), supplied)
    _check_rate_limit("provider", admin.id)
    key = await _resolve_key(installation, provider, supplied)
    if not key and provider != "ollama":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter an API key.")
    result = await _try_provider(provider, model, key)
    if not result["ok"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result["error"])
    # Only a key typed into the request is stored; an environment key stays
    # in the environment and a previously stored one is kept as it is.
    try:
        await installation.set_llm(provider, model, supplied, actor_id=admin.id)
    except RuntimeError as exc:
        # The stored keys no longer decrypt, and saving would silently
        # replace all of them with this one; DELETE /setup/secrets is the
        # owner's explicit way out. Any other RuntimeError is a bug.
        if str(exc) != UNREADABLE_KEYS_MESSAGE:
            raise
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=UNREADABLE_KEYS_MESSAGE)
    except ValueError as exc:
        # The service's own messages never quote the input.
        raise HTTPException(status_code=_UNPROCESSABLE, detail=str(exc))
    return {"ok": True}


@router.post("/telegram/test")
async def test_telegram(
    body: TelegramTokenBody, request: Request, admin: User = Depends(require_admin)
) -> dict[str, Any]:
    installation_service(request)
    token = _validated_telegram_token(body)
    _refuse_env_managed(_env_telegram_token(), token)
    _check_rate_limit("telegram", admin.id)
    return await _telegram_get_me(token)


@router.put("/telegram")
async def save_telegram(
    body: TelegramTokenBody, request: Request, admin: User = Depends(require_admin)
) -> dict[str, Any]:
    installation = installation_service(request)
    token = _validated_telegram_token(body)
    _refuse_env_managed(_env_telegram_token(), token)
    _check_rate_limit("telegram", admin.id)
    result = await _telegram_get_me(token)
    if not result["ok"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result["error"])
    # Saving fires the change listener, which (re)starts the poller.
    await installation.set_telegram_token(token, actor_id=admin.id)
    return {
        "ok": True,
        "bot_username": result["bot_username"],
        "running": _poller_running(request),
    }


@router.delete("/telegram", status_code=status.HTTP_204_NO_CONTENT)
async def clear_telegram(request: Request, admin: User = Depends(require_admin)) -> Response:
    installation = installation_service(request)
    # Clearing fires the change listener, which stops the poller.
    await installation.set_telegram_token(None, actor_id=admin.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/secrets", status_code=status.HTTP_204_NO_CONTENT)
async def clear_secrets(request: Request, admin: User = Depends(require_admin)) -> Response:
    """Discard every stored provider key, the stored bot token and the
    stored security service keys (Security -> Service keys).

    The documented way out after ENCRYPTION_KEY was rotated or lost: the
    old blobs can no longer be read, and the service refuses to overwrite
    them implicitly. Keys in the environment are untouched, and a cleared
    bot token stops the poller through the change listener."""
    installation = installation_service(request)
    await installation.clear_stored_secrets(actor_id=admin.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/complete")
async def complete_setup(
    body: CompleteBody, request: Request, admin: User = Depends(require_admin)
) -> dict[str, bool]:
    """Finish the wizard and store the registration switch (stored closed
    while ALLOW_REGISTRATION=false locks it; completing never fails on
    that)."""
    installation = installation_service(request)
    await installation.mark_setup_complete(
        allow_registration=body.allow_registration, actor_id=admin.id
    )
    return {"ok": True}


@router.put("/registration")
async def update_registration(
    body: RegistrationBody, request: Request, admin: User = Depends(require_admin)
) -> dict[str, bool]:
    """The owner's "allow other people to create accounts" switch, after
    setup (Settings). 409 while ALLOW_REGISTRATION=false in the server
    configuration locks registration closed: the stored switch would do
    nothing until the lock was removed, and would then open sign-up
    unannounced."""
    installation = installation_service(request)
    try:
        await installation.set_registration(body.allow_registration, actor_id=admin.id)
    except RegistrationLocked as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return {
        "ok": True,
        "allow_registration": body.allow_registration,
        "registration_open": await installation.registration_allowed(),
    }


# ── the one-key screen: a Claude key, proved by a real answer ─────────────
#
# The first run asks for one thing, an Anthropic key, and moves on only
# once Claude actually answered with it. Two calls, so each failure gets its
# own plain words: GET /v1/models proves the key, then one 1-token message
# on the default model proves the account can pay for an answer. The key
# goes from this request to the encrypted installation row and nowhere
# else: no response, log line or audit row carries it, only its last four
# characters come back, and the model is only ever told "connected".

CLAUDE_MODELS_URL = "https://api.anthropic.com/v1/models"
CLAUDE_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_KEY_PREFIX = "sk-ant-"
# What a sloppy paste wraps a key in: quotes (straight and curly), backticks.
_PASTE_WRAPPING = "\"'`‘’“”"

_KEY_WORDS = {
    "bad_key": "That key doesn't look right. Copy it again from the Claude page and paste it here.",
    "no_credit": (
        "Your Claude account has no credit yet. Add credit on the Claude page "
        "(Billing), then try again."
    ),
    "limit": (
        "Your Claude account hit a limit: too many tries, or the spending limit on the "
        "account. Wait a minute and try again, or raise the limit on the Claude page."
    ),
    "not_allowed": "This key isn't allowed to use Claude. Make a new key and paste that one.",
    "unreachable": "Crawler couldn't reach Claude. Check the internet connection and try again.",
}


class ClaudeKeyBody(BaseModel):
    # Plain str on purpose: a constraint failure would echo the key in the 422.
    api_key: str


def _claude_model() -> str:
    """The model a new install runs on, and the one the check asks."""
    return SUGGESTED_MODELS["anthropic"][0]


def _key_failure(code: str, text: Optional[str] = None) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": text or _KEY_WORDS[code]}


def _classify_claude_failure(resp: httpx.Response, model: str) -> dict[str, Any]:
    """Plain words for a refused check. Claude's own message is read only to
    tell the cases apart and is never passed on."""
    try:
        detail = str(((resp.json() or {}).get("error") or {}).get("message") or "").lower()
    except (ValueError, AttributeError):
        detail = ""
    code = resp.status_code
    if code == 401:
        return _key_failure("bad_key")
    if code == 402 or "credit balance" in detail:
        return _key_failure("no_credit")
    if code == 429 or "spend limit" in detail or "usage limit" in detail:
        return _key_failure("limit")
    if code == 403:
        return _key_failure("not_allowed")
    if code == 404:
        return _key_failure("not_allowed", f"This key can't use Crawler's model ({model}).")
    return _key_failure(
        "other", f"Claude answered with an error (HTTP {code}). Try again in a minute."
    )


async def _check_claude_key(key: str, model: str) -> dict[str, Any]:
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    try:
        async with httpx.AsyncClient(timeout=_PROVIDER_TEST_TIMEOUT_S) as client:
            resp = await client.get(CLAUDE_MODELS_URL, headers=headers)
            if resp.status_code == 200:
                resp = await client.post(
                    CLAUDE_MESSAGES_URL,
                    headers=headers,
                    json={
                        "model": model,
                        "max_tokens": 1,
                        "messages": [{"role": "user", "content": "Hi"}],
                    },
                )
    except httpx.HTTPError as exc:
        # The request carries the key in a header: only the type is logged.
        logger.info("claude_key_check_unreachable", error_type=type(exc).__name__)
        return _key_failure("unreachable")
    if resp.status_code == 200:
        return {"ok": True}
    logger.info("claude_key_check_refused", status=resp.status_code)
    return _classify_claude_failure(resp, model)


@router.post("/claude-key")
async def save_claude_key(
    body: ClaudeKeyBody, request: Request, admin: User = Depends(require_admin)
) -> dict[str, Any]:
    """Check a pasted Claude key in two steps and store it only when a real
    answer came back. Always 200: ``{ok, last4}`` or ``{ok: false, code,
    error}`` in plain words (codes: empty, bad_key, no_credit, limit,
    not_allowed, unreachable, other)."""
    installation = installation_service(request)
    key = body.api_key.strip().strip(_PASTE_WRAPPING).strip()
    if not key:
        return _key_failure("empty", "Paste your Claude key first.")
    _refuse_env_managed(_env_provider_key("anthropic"), key)
    if (
        not key.startswith(CLAUDE_KEY_PREFIX)
        or len(key) > _MAX_API_KEY_LENGTH
        or not key.isascii()
        or not key.isprintable()
        or " " in key
    ):
        # Checked before anything leaves the Mac: a password copied by
        # mistake is never sent to Anthropic.
        return _key_failure(
            "bad_key", "That doesn't look like a Claude key. A Claude key starts with sk-ant-."
        )
    _check_rate_limit("provider", admin.id)
    model = _claude_model()
    result = await _check_claude_key(key, model)
    if not result["ok"]:
        return result
    try:
        await installation.set_llm("anthropic", model, key, actor_id=admin.id)
    except RuntimeError as exc:
        if str(exc) != UNREADABLE_KEYS_MESSAGE:
            raise
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=UNREADABLE_KEYS_MESSAGE)
    return {"ok": True, "last4": key[-4:]}


# ── the Mac permissions screen ────────────────────────────────────────────
#
# Screen Recording and Accessibility at setup; Full Disk Access only for
# "Answer my texts". Each check is prompt-free and cheap, so the screen
# polls GET /mac every 1.5 s. Asking (the OS prompt, which macOS shows once
# per app) and showing the Settings pane are the owner's clicks.


def _accessibility() -> Optional[bool]:
    """Accessibility and Event Posting both: macOS lists them in one pane,
    and without Event Posting clicks silently do nothing."""
    trusted = accessibility_trusted()
    if trusted is None:
        return None
    return trusted and macos.post_event_preflight() is not False


def _ask_accessibility() -> None:
    accessibility_prompt()
    macos.post_event_request()


# name: (check, ask once, Settings pane). Full Disk Access has no prompt.
_MAC_PERMISSIONS: dict[
    str, tuple[Callable[[], Optional[bool]], Optional[Callable[[], Any]], str]
] = {
    "screen_recording": (
        macos.screen_capture_preflight,
        macos.screen_capture_request,
        macos.SCREEN_SETTINGS_URL,
    ),
    "accessibility": (_accessibility, _ask_accessibility, ACCESSIBILITY_SETTINGS_URL),
    "full_disk_access": (macos.full_disk_access, None, FULL_DISK_ACCESS_URL),
}


def _state(granted: Optional[bool]) -> str:
    return "unknown" if granted is None else ("granted" if granted else "denied")


def _mac_states() -> dict[str, str]:
    return {name: _state(check()) for name, (check, _ask, _url) in _MAC_PERMISSIONS.items()}


def _supervised() -> bool:
    """Whether the Mac app runs this backend and starts it again when it
    exits (desktop/src-tauri/src/supervisor.rs). Only crawler-native.sh sets
    FRONTEND_DIST; a dev server or a container is not restarted."""
    return sys.platform == "darwin" and bool(settings.FRONTEND_DIST)


class MacActionBody(BaseModel):
    action: Literal["request", "show"]


async def _audit_setup(db: AsyncSession, admin: User, action: str, endpoint: str, data: dict) -> None:
    await append_audit_log(
        db,
        user_id=admin.id,
        connector_name="installation",
        action=action,
        endpoint=endpoint,
        scope_used="admin",
        status=AuditStatus.approved,
        request_data=data,
    )
    await db.commit()


@router.get("/mac")
async def mac_permissions(_admin: User = Depends(require_admin)) -> dict[str, Any]:
    """granted / denied / unknown per permission, and whether Restart works."""
    return {
        "mac": sys.platform == "darwin",
        "permissions": await asyncio.to_thread(_mac_states),
        "can_restart": _supervised(),
    }


@router.post("/mac/{name}")
async def mac_permission_action(
    name: str,
    body: MacActionBody,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """``request``: macOS's own prompt (it shows once per app; a permission
    without one opens its pane instead). ``show``: open System Settings on
    the pane."""
    entry = _MAC_PERMISSIONS.get(name)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown permission")
    if sys.platform != "darwin":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This is only on a Mac.")
    check, ask, url = entry
    if body.action == "request" and ask is not None:
        await asyncio.to_thread(ask)
    else:
        await asyncio.to_thread(macos.open_settings, url)
    # The capability report caches probes for a few seconds.
    capabilities.clear_probe_cache()
    installation_service(request).invalidate()
    await _audit_setup(
        db, admin, "mac_permission_requested", request.url.path, {"permission": name, "action": body.action}
    )
    return {"ok": True, "state": _state(await asyncio.to_thread(check))}


@router.post("/restart")
async def restart_crawler(
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, bool]:
    """A Screen Recording grant reaches a process only once it starts again.
    Under the Mac app this backend exits on its own, after answering, and
    the app's supervisor starts it again in about a second. Anywhere else
    nothing happens and ``restarting`` is false: the page then asks the
    owner to quit and reopen Crawler."""
    if not _supervised():
        return {"restarting": False}
    await _audit_setup(db, admin, "crawler_restart_requested", request.url.path, {})
    # SIGTERM is uvicorn's graceful shutdown; the pid file stays, which is
    # what the supervisor reads as "start it again".
    asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)
    return {"restarting": True}


# ── "Sign in once": Crawler's browser, opened on sites the owner named ────

# A bare site name: "opentable.com", "www.amazon.com". Owner-typed (or the
# setup chat's suggestion the owner can edit); never a path, port or address.
_SITE_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_MAX_SIGN_IN_SITES = 5


class SignInBody(BaseModel):
    sites: list[str] = Field(max_length=_MAX_SIGN_IN_SITES)


def _site_url(raw: str) -> Optional[str]:
    host = raw.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    return f"https://{host}/" if _SITE_RE.fullmatch(host) else None


@router.post("/sign-in")
async def open_sign_in(
    body: SignInBody,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Open each site in Crawler's own browser and hand the window to the
    owner, who signs in by hand (Crawler never types a password). The
    egress guard checks each URL as it does for the agent."""
    urls = [u for u in (_site_url(s) for s in body.sites) if u]
    if not urls:
        raise HTTPException(
            status_code=_UNPROCESSABLE, detail="Type a site name, like opentable.com."
        )
    toolkit = getattr(request.app.state, "browser_read", None)
    if toolkit is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Crawler's browser is not running."
        )
    result = await toolkit.open_for_sign_in(urls, user_id=str(admin.id))
    await _audit_setup(
        db, admin, "sign_in_sites_opened", request.url.path, {"opened": result.get("opened", [])}
    )
    return result
