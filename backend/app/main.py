"""
Main entry point for the FastAPI Market Sentiment Analyzer backend.

Configures CORS, middleware, global error handling, logging, and endpoints.

Phase 1 changes:
  - seed_database_if_empty() runs in a background task to avoid blocking startup.
  - supervised_task() wraps background coroutines with exponential-backoff restart.
  - ensure_indexes() is called at startup before tasks are spawned.
  - Correlation ID middleware injects X-Request-ID into every request and response.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Coroutine, Dict, cast

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from slowapi.errors import RateLimitExceeded
from slowapi import _rate_limit_exceeded_handler

from backend.app.api.v1.endpoints import router as api_router
from backend.app.api.v1.registry import router as registry_router
from backend.app.core.limiter import limiter
from backend.app.core.config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")

# ──────────────────────────────────────────────────────────────────────────────
# Structured logging helper
# ──────────────────────────────────────────────────────────────────────────────


def log_event(level: int, event: str, **kwargs: Any) -> None:
    """
    Logs a structured JSON event to stdout.

    Args:
        level: Logging level constant (e.g. logging.INFO).
        event: Stable snake_case event identifier.
        **kwargs: Additional key-value metadata for the log entry.
    """
    log_data: Dict[str, Any] = {"event": event, "timestamp": time.time(), **kwargs}
    logger.log(level, json.dumps(log_data))


# ──────────────────────────────────────────────────────────────────────────────
# Supervised background task wrapper
# ──────────────────────────────────────────────────────────────────────────────

_BACKOFF_START_SECONDS = settings.TASK_BACKOFF_START
_BACKOFF_MAX_SECONDS = settings.TASK_BACKOFF_MAX
_HEALTHY_RUN_SECONDS = settings.TASK_HEALTHY_RUN_SECONDS


async def supervised_task(
    coro_fn: Callable[[], Coroutine[Any, Any, None]],
    name: str,
) -> None:
    """
    Runs a coroutine factory in a supervised loop with exponential backoff.

    On every crash the coroutine is restarted after a delay that doubles on
    each consecutive failure, capped at _BACKOFF_MAX_SECONDS. The backoff
    counter resets if the coroutine runs for at least _HEALTHY_RUN_SECONDS.

    Args:
        coro_fn: Zero-argument callable that returns the coroutine to supervise.
        name: Human-readable task name used in log events.
    """
    backoff = _BACKOFF_START_SECONDS

    while True:
        started_at = time.monotonic()
        try:
            await coro_fn()
            # If the coroutine returns normally, treat it as a healthy run
            backoff = _BACKOFF_START_SECONDS
        except asyncio.CancelledError:
            log_event(logging.INFO, "task_cancelled", task=name)
            return
        except Exception as exc:
            elapsed = time.monotonic() - started_at
            if elapsed >= _HEALTHY_RUN_SECONDS:
                backoff = _BACKOFF_START_SECONDS

            log_event(
                logging.ERROR,
                "task_crashed",
                task=name,
                error=str(exc),
                backoff_seconds=backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX_SECONDS)


# ──────────────────────────────────────────────────────────────────────────────
# Application lifespan
# ──────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app_inst: FastAPI) -> AsyncIterator[None]:
    """
    Lifespan event manager.

    Startup sequence:
      1. Ping MongoDB.
      2. Ensure all indexes exist.
      3. Seed the database in a background task (non-blocking).
      4. Spawn supervised background workers.

    Shutdown:
      Cancels all spawned tasks and awaits their termination.
    """
    from backend.app.core.database import ping_database, ensure_indexes
    from backend.app.handlers.factory import handler_factory
    from backend.app.services.market_data import (
        seed_database_if_empty,
        background_update_loop,
        hourly_aggregation_loop,
    )
    from backend.app.services.parser import rss_parser_loop
    from backend.app.services.sentiment_engine import sentiment_engine
    from backend.app.services.registry import dynamic_registry
    from backend.app.core.seed import (
        get_default_assets,
        DEFAULT_CRYPTO_LEXICON,
        DEFAULT_MULTI_WORD_LEXICON,
    )
    from backend.app.schemas.registry import AssetConfig, LexiconConfig

    # 1. Seed defaults into registry
    default_assets = [AssetConfig(**cfg) for cfg in get_default_assets()]
    default_lexicon = LexiconConfig(
        id="global",
        crypto_lexicon=DEFAULT_CRYPTO_LEXICON,
        multi_word_lexicon=DEFAULT_MULTI_WORD_LEXICON,
    )
    await dynamic_registry.initialize_defaults(default_assets, default_lexicon)
    # Without this the local (VADER) fallback has an empty lexicon and scores everything 0.
    await sentiment_engine.reload()

    # 2. Bootstrap the asset handler factory
    await handler_factory.bootstrap(dynamic_registry)
    log_event(
        logging.INFO,
        "handler_factory_bootstrapped",
        total_assets=len(handler_factory),
        assets=handler_factory.asset_ids(),
    )

    is_render = os.environ.get("RENDER", "").lower() in ("true", "1", "yes")

    db_ok = await ping_database()
    if not db_ok:
        log_event(
            logging.CRITICAL,
            "db_connection_failed",
            details="Could not ping MongoDB at startup.",
        )
    else:
        log_event(
            logging.INFO,
            "db_connection_established",
            details="MongoDB ping successful.",
        )
        await ensure_indexes()
        log_event(logging.INFO, "db_indexes_ensured", details="MongoDB indexes ready.")

        # Hydrate aggregator on startup from existing raw ticks of the current hour.
        # A hydration failure is non-fatal: the aggregator starts with an empty buffer
        # and will reconstruct state from new incoming ticks.
        from backend.app.services.aggregator import aggregator

        try:
            await aggregator.hydrate_from_db()
        except Exception as hydrate_exc:
            log_event(
                logging.WARNING,
                "aggregator_hydration_skipped",
                details="Aggregator will start with empty buffer.",
                error=str(hydrate_exc),
            )

    if is_render:
        if settings.JWT_SECRET_KEY == "CHANGE_ME_IN_PRODUCTION_USE_ENV_VAR":
            log_event(
                logging.CRITICAL,
                "security_config_error",
                details="JWT_SECRET_KEY is configured with the default hardcoded fallback! "
                "You MUST set a secure JWT_SECRET_KEY as an environment variable in the Render Dashboard.",
            )
            raise RuntimeError(
                "Production startup aborted: Insecure JWT_SECRET_KEY environment variable is missing."
            )

        llm_url = os.environ.get("LLM_API_URL", "")
        if not llm_url:
            log_event(
                logging.WARNING,
                "llm_not_configured",
                details="LLM_API_URL is not set — running in simulation mode.",
            )

    # Non-blocking seed so Render health checks pass immediately
    asyncio.create_task(seed_database_if_empty())

    sim_task = asyncio.create_task(
        supervised_task(background_update_loop, "background_update_loop")
    )
    rss_task = asyncio.create_task(supervised_task(rss_parser_loop, "rss_parser_loop"))
    agg_task = asyncio.create_task(
        supervised_task(hourly_aggregation_loop, "hourly_aggregation_loop")
    )

    log_event(
        logging.INFO,
        "app_startup_complete",
        details="Listening for requests.",
    )

    yield

    sim_task.cancel()
    rss_task.cancel()
    agg_task.cancel()
    try:
        await asyncio.gather(sim_task, rss_task, agg_task, return_exceptions=True)
    except asyncio.CancelledError:
        pass
    log_event(
        logging.INFO, "backend_stopped", details="Background tasks cleanly cancelled."
    )


# ──────────────────────────────────────────────────────────────────────────────
# FastAPI application
# ──────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Market Sentiment Analyzer API",
    description="Backend API providing price metrics and LLM-processed sentiment data.",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, cast(Any, _rate_limit_exceeded_handler))

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ──────────────────────────────────────────────────────────────────────────────
# Middleware
# ──────────────────────────────────────────────────────────────────────────────


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next: Any) -> Response:
    """
    Injects a correlation ID into every request for end-to-end traceability.

    Reads X-Request-ID from the incoming headers if present; otherwise generates
    a new UUID4. Stores the value in `request.state.correlation_id` and echoes
    it back in the response header X-Request-ID.

    Args:
        request: The incoming Starlette request.
        call_next: The next middleware or route handler.

    Returns:
        The response with X-Request-ID header attached.
    """
    correlation_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.correlation_id = correlation_id

    response: Response = await call_next(request)
    response.headers["X-Request-ID"] = correlation_id
    return response


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next: Any) -> Response:
    """
    Injects essential security headers into every response.
    """
    response: Response = await call_next(request)
    response.headers["Strict-Transport-Security"] = (
        "max-age=31536000; includeSubDomains"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    # Basic CSP: allow self, and standard WebSockets/API calls.
    # Note: If more external domains are needed for images/scripts, they must be added here.
    csp = (
        "default-src 'self'; "
        "connect-src 'self' https://api.coingecko.com wss: ws: https://toncenter.com; "
        "img-src 'self' data: https:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-eval' 'unsafe-inline';"
    )
    response.headers["Content-Security-Policy"] = csp
    return response


@app.middleware("http")
async def log_requests_middleware(request: Request, call_next: Any) -> Response:
    """
    Logs every incoming request and its response in a structured format.

    Args:
        request: The Starlette/FastAPI request object.
        call_next: The next request handler in the middleware chain.

    Returns:
        The response returned by the route handler.
    """
    start_time: float = time.time()
    path: str = request.url.path
    method: str = request.method
    client_host: str = request.client.host if request.client else "unknown"
    correlation_id: str = getattr(request.state, "correlation_id", "")

    log_event(
        logging.INFO,
        "request_received",
        method=method,
        path=path,
        client=client_host,
        correlation_id=correlation_id,
    )

    try:
        response: Response = await call_next(request)
        process_time: float = time.time() - start_time
        log_event(
            logging.INFO,
            "request_processed",
            method=method,
            path=path,
            status_code=response.status_code,
            duration_ms=round(process_time * 1000, 2),
            correlation_id=correlation_id,
        )
        return response
    except Exception as exc:
        process_time = time.time() - start_time
        log_event(
            logging.ERROR,
            "request_failed",
            method=method,
            path=path,
            error_class=exc.__class__.__name__,
            error_message=str(exc),
            duration_ms=round(process_time * 1000, 2),
            correlation_id=correlation_id,
        )
        raise exc


# ──────────────────────────────────────────────────────────────────────────────
# Exception handlers
# ──────────────────────────────────────────────────────────────────────────────


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """
    Global handler for Starlette/FastAPI HTTPExceptions.

    Args:
        request: The Starlette/FastAPI request object.
        exc: The HTTP exception raised.

    Returns:
        JSONResponse with details of the HTTP error.
    """
    log_event(
        logging.WARNING,
        "http_exception",
        path=request.url.path,
        status_code=exc.status_code,
        detail=exc.detail,
        correlation_id=getattr(request.state, "correlation_id", ""),
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": "HTTP_EXCEPTION",
            "message": exc.detail,
            "status_code": exc.status_code,
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """
    Global handler for Pydantic input validation exceptions.

    Args:
        request: The Starlette/FastAPI request object.
        exc: The validation exception raised.

    Returns:
        JSONResponse detailing the validation parameters that failed.
    """
    errors = exc.errors()
    log_event(
        logging.WARNING,
        "validation_exception",
        path=request.url.path,
        errors=errors,
        correlation_id=getattr(request.state, "correlation_id", ""),
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "error": "VALIDATION_ERROR",
            "message": "Input validation failed.",
            "details": errors,
        },
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """
    Global catch-all handler for unhandled exceptions.

    Args:
        request: The Starlette/FastAPI request object.
        exc: The unhandled exception raised.

    Returns:
        JSONResponse with a generic error code and message.
    """
    log_event(
        logging.CRITICAL,
        "unhandled_system_exception",
        path=request.url.path,
        error_class=exc.__class__.__name__,
        error_message=str(exc),
        correlation_id=getattr(request.state, "correlation_id", ""),
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected error occurred. Please try again later.",
        },
    )


# ──────────────────────────────────────────────────────────────────────────────
# Health check
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/health", status_code=status.HTTP_200_OK)
async def health_check() -> Dict[str, str]:
    """
    Simple API health check endpoint for uptime monitors.

    Returns:
        Dictionary with status and service name.
    """
    return {"status": "healthy", "service": "Market Sentiment Analyzer API"}


# ──────────────────────────────────────────────────────────────────────────────
# Routers
# ──────────────────────────────────────────────────────────────────────────────

app.include_router(api_router, prefix="/api/v1")
app.include_router(registry_router, prefix="/api/v1/registry", tags=["Registry"])
