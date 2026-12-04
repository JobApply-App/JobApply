"""
FastAPI authentication dependencies.

JWKS/HS256 verification logic (the JWT crypto core) lives in
backend/services/auth_utils.py — see that module's docstring for the JOB-6
singleton note. This file only wires that verification into FastAPI:
extracting the Bearer header, calling into auth_utils, resolving is_admin via
a DB lookup, and rate limiting. No JWT verification logic is duplicated here.

Setup
─────
  backend/.env should contain at least one of:
    SUPABASE_URL=https://<ref>.supabase.co   ← enables RS256/JWKS
    SUPABASE_JWT_SECRET=<raw-secret>         ← HS256 fallback only

NOTE — no `from __future__ import annotations` in this module, on purpose.
With postponed annotations, FastAPI (on Python 3.9) cannot resolve the
`request: Request` annotation on RateLimiter.__call__ (a callable-instance
dependency) and silently degrades it to a REQUIRED QUERY PARAMETER named
`request`, making every rate-limited endpoint return 422 for all callers.
All annotations below are runtime-valid on 3.9 without the future import.
"""
import asyncio
import logging
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.core.errors import AppError
from backend.services.auth_utils import (
    SUPABASE_URL_NORMALIZED as _SUPABASE_URL,
    JWT_SECRET as _JWT_SECRET,
    verify_rs256 as _verify_rs256_identity,
    verify_hs256 as _verify_hs256_identity,
)

logger = logging.getLogger(__name__)

# ── FastAPI plumbing ──────────────────────────────────────────────────────────

# auto_error=False lets us return a descriptive 401 body ourselves
_bearer = HTTPBearer(auto_error=False)


@dataclass
class CurrentUser:
    user_id:  str
    email:    str  = field(default="")
    name:     str  = field(default="")
    is_admin: bool = field(default=False)


_IS_ADMIN_CACHE: dict[str, tuple[float, bool]] = {}
_IS_ADMIN_CACHE_LOCK = threading.Lock()
_IS_ADMIN_CACHE_TTL_SECONDS = 60.0   # bounds how stale a privilege change can be


def _load_is_admin(user_id: str) -> bool:
    """
    profiles.is_admin lookup, cached in-process for _IS_ADMIN_CACHE_TTL_SECONDS.

    Runs on every authenticated request (via get_current_user), but is_admin
    changes are rare (an operator manually flips one DB row) — a short TTL
    cache turns almost every call into a dict read instead of a network round
    trip to Postgres, while still bounding staleness: a privilege change is
    picked up within _IS_ADMIN_CACHE_TTL_SECONDS by every process on its own,
    no cross-process invalidation needed. Absent row (or any DB error) →
    False, same as the uncached lookup.

    Not Redis-backed: this is a single-boolean, per-user value with a
    deliberately short TTL — the added latency/ops cost of a shared cache
    only pays off once is_admin needs to be consistent *across* multiple
    backend instances, which isn't the case here.
    """
    from backend.repositories.profile_repository import is_admin_lookup

    now = time.monotonic()
    with _IS_ADMIN_CACHE_LOCK:
        cached = _IS_ADMIN_CACHE.get(user_id)
        if cached is not None and now - cached[0] < _IS_ADMIN_CACHE_TTL_SECONDS:
            return cached[1]

    value = is_admin_lookup(user_id)
    with _IS_ADMIN_CACHE_LOCK:
        _IS_ADMIN_CACHE[user_id] = (now, value)
    return value


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> CurrentUser:
    """
    FastAPI dependency: verifies a Supabase Bearer JWT and returns the caller's
    identity.

    Raises HTTP 503 when neither SUPABASE_URL nor SUPABASE_JWT_SECRET is set.
    Raises HTTP 401 for a missing/expired/invalid token or absent `sub` claim.

    Inject with:
        user: CurrentUser = Depends(get_current_user)
    """
    # ── Server misconfiguration check ─────────────────────────────────────────
    if not _SUPABASE_URL and not _JWT_SECRET:
        raise AppError("auth_not_configured",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Authentication is not configured on this server. "
                "Add SUPABASE_URL=https://<ref>.supabase.co to backend/.env."
            ),
        )

    # ── Token presence check ──────────────────────────────────────────────────
    if credentials is None:
        raise AppError("auth_required",
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    import jwt
    from jwt import PyJWTError as JWTError

    token = credentials.credentials

    # ── RS256/JWKS path ───────────────────────────────────────────────────────
    # Verification itself runs entirely in auth_utils (the JWKS singleton) —
    # this file never touches the JWKS cache or decodes a token directly.
    if _SUPABASE_URL:
        identity = await _verify_rs256_identity(token, jwt, JWTError)
    else:
        # ── HS256 fallback ────────────────────────────────────────────────────
        identity = _verify_hs256_identity(token, jwt, JWTError)

    user = CurrentUser(user_id=identity.user_id, email=identity.email, name=identity.name)
    # _load_is_admin is a blocking DB round trip. This function is `async def`
    # (required above for `await _verify_rs256_identity`), so a bare call here
    # would run ON the event loop and stall every other in-flight request for
    # its duration — asyncio.to_thread hands it to a worker thread instead.
    user.is_admin = await asyncio.to_thread(_load_is_admin, user.user_id)
    return user


async def require_admin(
    user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """
    FastAPI dependency for admin-only routes (Phase 2 foundation — defined
    and exported, not yet mounted on any route).

        user: CurrentUser = Depends(require_admin)
    """
    if not user.is_admin:
        raise AppError("admin_only",
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )
    return user


# ══════════════════════════════════════════════════════════════════════════════
# Rate limiting — lightweight, memory-backed, dependency-injectable
# ══════════════════════════════════════════════════════════════════════════════
#
# A sliding-window counter keyed per identity (authenticated user_id when a
# Bearer token is present, else the client IP). No external store (Redis, etc.)
# — a process-local dict of timestamp deques, guarded by a lock so it is safe
# under the threadpool that runs sync path operations.
#
# Buckets are namespaced by `scope` so an endpoint's strict LLM budget and the
# standard budget are counted independently for the same identity.
#
# NOTE: state is per-process. Behind multiple workers each has its own window,
# so effective limits scale with worker count — acceptable for abuse/overload
# protection at this stage; swap the backing store for Redis if global limits
# are later required.

_RATE_BUCKETS: dict[str, deque] = defaultdict(deque)
_RATE_LOCK = threading.Lock()
_RATE_MAX_KEYS = 50_000   # opportunistic-cleanup threshold to bound memory


# Verified token -> user id, so a token is checked once per couple of minutes
# for rate keying rather than on every request (auth verifies it again anyway).
_RATE_SUB_CACHE: dict[str, tuple[float, str]] = {}
_RATE_SUB_TTL = 120.0
_RATE_SUB_MAX = 10_000


async def _verified_sub(token: str) -> Optional[str]:
    """The token's user id if its signature verifies, else None."""
    now = time.monotonic()
    hit = _RATE_SUB_CACHE.get(token)
    if hit and hit[0] > now:
        return hit[1]
    import jwt
    from jwt import PyJWTError as JWTError
    try:
        if _SUPABASE_URL:
            identity = await _verify_rs256_identity(token, jwt, JWTError)
        else:
            identity = _verify_hs256_identity(token, jwt, JWTError)
    except Exception:
        return None
    if len(_RATE_SUB_CACHE) >= _RATE_SUB_MAX:
        _RATE_SUB_CACHE.clear()
    _RATE_SUB_CACHE[token] = (now + _RATE_SUB_TTL, identity.user_id)
    return identity.user_id


async def optional_user_id(request: Request) -> Optional[str]:
    """The caller's user id when the request carries a valid Supabase token,
    else None. For endpoints open to signed-out visitors that behave better
    when they know who is signed in (Eliya's support chat)."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() != "bearer ":
        return None
    token = auth[7:].strip()
    return await _verified_sub(token) if token else None


async def _rate_identity(request: Request) -> str:
    """
    Caller identity for rate keying.

    The user id from a token whose signature verifies. It used to be read
    from the token WITHOUT verification: a caller minting a fake token with a
    new `sub` per request got a fresh, empty bucket every time — no limit at
    all. A token that does not verify now lands in one shared "unverified"
    bucket per peer, so forging tokens no longer escapes the limit; real
    users always carry a valid token. Requests with no token fall back to
    the client IP.
    """
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        token = auth[7:].strip()
        if token:
            sub = await _verified_sub(token)
            if sub:
                return f"user:{sub}"
            return f"unverified:{_client_ip(request)}"
    return f"ip:{_client_ip(request)}"


def _client_ip(request: Request) -> str:
    """The caller's address, seen through the proxies we run behind."""
    client = request.client
    host   = client.host if client else "unknown"
    # Trusted-proxy hop: the Next.js server proxies public traffic from
    # 127.0.0.1, which would collapse every anonymous visitor into one bucket.
    # Honour X-Forwarded-For ONLY when the direct peer is loopback — a remote
    # caller can't spoof its way into a fresh bucket because their XFF header
    # is ignored unless they already own the local proxy.
    if host in ("127.0.0.1", "::1", "localhost"):
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    # Behind Render's load balancer the direct peer is one of a handful of
    # internal 10.x addresses (production logs, 2026-10-31), so every
    # anonymous visitor shared a few buckets and one abuser could exhaust
    # them for everyone. The balancer appends the address it received the
    # connection from to X-Forwarded-For, so the LAST entry is the real
    # client; anything before it was sent by the client and is not trusted.
    if _is_private_peer(host):
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-1]
    return host


def _is_private_peer(host: str) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


_REDIS = {"client": None, "ready": False}


def _redis_client():
    """The shared Redis client for rate limiting, or None when REDIS_URL is unset."""
    if not _REDIS["ready"]:
        _REDIS["ready"] = True
        from backend.config import REDIS_URL
        if REDIS_URL:
            import redis.asyncio as aioredis
            _REDIS["client"] = aioredis.from_url(REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5)
            logger.info("[rate-limit] counters in Redis")
    return _REDIS["client"]


class RateLimiter:
    """
    FastAPI dependency enforcing `max_requests` per `window_seconds` per caller.

    Usage — router-level:   APIRouter(dependencies=[Depends(llm_rate_limit)])
            per-route:       @router.post(..., dependencies=[Depends(llm_rate_limit)])

    Raises 429 (with a Retry-After header) when the window is saturated.
    """

    def __init__(self, max_requests: int, window_seconds: int = 60, scope: str = "default"):
        self.max_requests   = max_requests
        self.window_seconds = window_seconds
        self.scope          = scope

    async def __call__(self, request: Request) -> None:
        key = f"{self.scope}:{await _rate_identity(request)}"
        if await self._check_redis(key):
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with _RATE_LOCK:
            # Opportunistic memory bound: drain fully-expired buckets when the
            # key space grows large (cheap amortised cleanup, no timers).
            if len(_RATE_BUCKETS) > _RATE_MAX_KEYS:
                for k in [k for k, dq in _RATE_BUCKETS.items() if not dq or dq[-1] < cutoff]:
                    del _RATE_BUCKETS[k]

            bucket = _RATE_BUCKETS[key]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                raise self._limited(int(self.window_seconds - (now - bucket[0])) + 1)
            bucket.append(now)

    def _limited(self, retry_after: int) -> AppError:
        return AppError("rate_limited",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please slow down and try again shortly.",
            headers={"Retry-After": str(max(1, retry_after))},
        )

    async def _check_redis(self, key: str) -> bool:
        """
        Count this request in Redis when REDIS_URL is set; True = handled.

        Fixed window (INCR + EXPIRE on a per-window key): one round trip, and
        every instance sees the same count. Any Redis error falls back to the
        in-memory window rather than failing the request — a limiter outage
        must not become an API outage.
        """
        client = _redis_client()
        if client is None:
            return False
        window = int(time.time() // self.window_seconds)
        rkey = f"rl:{key}:{window}"
        try:
            pipe = client.pipeline()
            pipe.incr(rkey)
            pipe.expire(rkey, self.window_seconds + 1)
            count, _ = await pipe.execute()
        except Exception as exc:
            logger.warning("[rate-limit] Redis unavailable, using in-memory limits: %s", exc)
            return False
        if count > self.max_requests:
            raise self._limited(int(self.window_seconds - time.time() % self.window_seconds) + 1)
        return True


# Shared limiter instances — import and attach as route/router dependencies.
#   llm_rate_limit      → strict budget for expensive LLM-generation endpoints
#   standard_rate_limit → generous budget for ordinary reads/writes
#   webhook_rate_limit  → strict budget for unauthenticated inbound webhooks
llm_rate_limit      = RateLimiter(max_requests=10, window_seconds=60, scope="llm")
standard_rate_limit = RateLimiter(max_requests=60, window_seconds=60, scope="std")
webhook_rate_limit  = RateLimiter(max_requests=30, window_seconds=60, scope="webhook")
# The feed "sync" actions re-read and re-score the user's whole feed — heavy
# on database egress (the Supabase free plan's binding limit), with no reason
# to run more than occasionally.
sync_rate_limit     = RateLimiter(max_requests=2, window_seconds=600, scope="sync")
# PDF renders share one browser slot (services/chromium_slot.py): one user
# flipping designs as fast as they can click should not fill the queue for
# everyone. 20 a minute is far above any real editing pace.
pdf_rate_limit      = RateLimiter(max_requests=20, window_seconds=60, scope="pdf")


# ── Daily CV-generation cap ──────────────────────────────────────────────────
# Deliberately NOT a RateLimiter instance: that class is an in-memory sliding
# window keyed by (possibly-unverified) caller identity, sized in seconds —
# right for burst protection, wrong for a DAILY cap. It would reset for free
# every process restart (Render free-tier sleep/wake happens through the
# day — see config.py's DISCOVERY_INTERVAL_SECONDS comment), and daily spend
# control is exactly the case where that matters. This checks a DB table
# instead (backend/models/cv_generation.py), which survives restarts.
#
# 2026-08-21: 4/day — an explicit starting cap while a real usage/cost
# baseline is established, easy to raise once real numbers exist. Runs
# AFTER get_current_user (declared above in this file) so it always has a
# real, verified user_id to query by — not the unverified-JWT-sub keying
# RateLimiter uses for anonymous/pre-auth throttling, which this endpoint
# doesn't need since every /tailor caller is already authenticated.
DAILY_CV_GENERATION_CAP = 4


async def daily_generation_limit(user: CurrentUser = Depends(get_current_user)) -> None:
    """
    FastAPI dependency: reject with 429 once the caller has generated
    DAILY_CV_GENERATION_CAP CVs today (UTC). Attach alongside
    get_current_user on POST /tailor — see resumes.py.

    Only counts successful generations: cv_generation_repository.record()
    is called by the route AFTER a CV is actually built, so a failed
    generation (missing_data, an agent error) never burns the user's quota
    for something that produced nothing.
    """
    from backend.repositories import cv_generation_repository

    # Admins (the founder, testing the writer) have no daily count; the
    # dollar ceiling, daily_ai_spend_limit, still applies (Ron, 2026-12-04).
    if user.is_admin:
        return
    used = cv_generation_repository.count_today(user.user_id)
    if used >= DAILY_CV_GENERATION_CAP:
        raise AppError("daily_cv_limit",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"You've reached today's limit of {DAILY_CV_GENERATION_CAP} CV "
                "generations. This resets at midnight UTC — try again then, or "
                "use the Live Editor to refine your current CV instead of "
                "generating a new one."
            ), limit=DAILY_CV_GENERATION_CAP,
        )


DAILY_ANALYSIS_CAP = 10


def consume_daily_analysis(user_id: str) -> None:
    """
    Count one AI analysis a user asked for (opening a job that has no
    analysis yet, or pasting a job link to analyse), and reject with 429
    once DAILY_ANALYSIS_CAP is reached today (UTC).

    Called inline, right before the LLM work, rather than as a route
    dependency: opening a job that is already analysed costs nothing and must
    not count. Counted on the attempt, like the background budget
    (services/llm_budget.py), because the cost is incurred by the attempt.
    The counter lives in the kv table so a restart does not reset it.
    """
    from datetime import datetime, timezone

    from backend.repositories import kv_repository

    key = f"daily_analysis:{user_id}:{datetime.now(timezone.utc).date().isoformat()}"
    entry = kv_repository.get(key)
    try:
        used = int(entry.value) if entry else 0
    except (TypeError, ValueError):
        used = 0
    if used >= DAILY_ANALYSIS_CAP:
        raise AppError("daily_analysis_limit",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"You've reached today's limit of {DAILY_ANALYSIS_CAP} AI job "
                "analyses. This resets at midnight UTC."
            ), limit=DAILY_ANALYSIS_CAP,
        )
    kv_repository.upsert(key, str(used + 1))


DAILY_CHAT_MESSAGE_CAP = 15


async def daily_chat_limit(user: CurrentUser = Depends(get_current_user)) -> None:
    """
    FastAPI dependency: reject with 429 once the caller has sent
    DAILY_CHAT_MESSAGE_CAP Ariel messages today (UTC), across both chat
    surfaces (POST /chat/stream and POST /chat/ariel/private).

    15/day (lowered from 40 by Ron, 2026-10-31) covers two or three real
    conversations for someone using Ariel as a career assistant, while
    stopping the case that actually drives cost: a
    single very long, continuous session. Each request resends the full
    system prompt plus the growing history, so cost per turn rises through a
    session, not just message count — a firm daily ceiling is what actually
    bounds worst-case spend per account, since a per-minute burst limit
    (llm_rate_limit, already applied) does not.
    """
    from backend.repositories import chat_message_log_repository

    used = chat_message_log_repository.count_today(user.user_id)
    if used >= DAILY_CHAT_MESSAGE_CAP:
        raise AppError("daily_chat_limit",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"You've reached today's limit of {DAILY_CHAT_MESSAGE_CAP} messages "
                "with Ariel. This resets at midnight UTC."
            ), limit=DAILY_CHAT_MESSAGE_CAP,
        )


DAILY_AI_SPEND_CAP_USD = 2.0


async def daily_ai_spend_limit(user: CurrentUser = Depends(get_current_user)) -> None:
    """
    FastAPI dependency: reject with 429 once the estimated AI spend on the
    caller's behalf today (UTC) reaches DAILY_AI_SPEND_CAP_USD.

    A ceiling behind the per-feature caps above, not instead of them. Several
    AI routes (CV copilot and revise, profile research, CV upload, the
    profile interview, Ariel's probe) have only the per-minute burst limit, so
    one account looping one of them had no daily bound at all. The sum comes
    from llm_usage (written by llm_client for every call, background matching
    included), so it bounds what an account costs in a day however the spend
    is spread across features.

    $2 sits well above a heavy real day: 15 Ariel messages at ~$0.065 plus a
    few CVs and the feed's matching come to roughly $1.3.
    """
    from backend.repositories import llm_usage_repository

    try:
        spent = await asyncio.to_thread(llm_usage_repository.spend_today, user.user_id)
    except Exception as exc:
        # Open, and loud: this is a backstop behind the per-feature caps, and
        # a fault in the usage log must not take every AI feature down with it.
        logger.error("[deps] DAILY AI SPEND CHECK DID NOT RUN user_id=%s: %s", user.user_id, type(exc).__name__)
        return
    if spent >= DAILY_AI_SPEND_CAP_USD:
        logger.warning("[deps] daily AI spend ceiling reached user_id=%s spent=%.2f", user.user_id, spent)
        raise AppError("daily_ai_limit",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="You've reached today's AI usage limit. This resets at midnight UTC.",
        )


DAILY_PUBLIC_CHAT_CAP_PER_IP = 30


def consume_daily_public_chat(client_ip: str) -> None:
    """
    Count one message to Eliya's public chat from client_ip, and reject with
    429 once DAILY_PUBLIC_CHAT_CAP_PER_IP is reached today (UTC).

    The public chat needs no account, so the only daily bound is per address.
    Before this, the per-minute limits allowed one address ~14,000 messages a
    day. Kept in kv_store like consume_daily_analysis, so a restart does not
    reset it.
    """
    from datetime import datetime, timezone

    from backend.repositories import kv_repository

    key = f"daily_public_chat:{client_ip}:{datetime.now(timezone.utc).date().isoformat()}"
    entry = kv_repository.get(key)
    try:
        used = int(entry.value) if entry else 0
    except (TypeError, ValueError):
        used = 0
    if used >= DAILY_PUBLIC_CHAT_CAP_PER_IP:
        raise AppError("daily_public_chat_limit",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="You've reached today's message limit. This resets at midnight UTC.",
            limit=DAILY_PUBLIC_CHAT_CAP_PER_IP,
        )
    kv_repository.upsert(key, str(used + 1))
