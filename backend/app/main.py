import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import auth, groups, profiles
from app.config import get_settings
from app.supabase import Supabase, SupabaseUnavailable


class HealthResponse(BaseModel):
    status: str
    environment: str


def create_app(transport: httpx2.AsyncBaseTransport | None = None) -> FastAPI:
    """Build the application. `transport` replaces the network connection to Supabase in tests."""
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    # Request URLs contain user ids, and debug output contains credentials.
    for name in ("httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not settings.accounts_configured:
            logging.getLogger("app").warning("Supabase is not configured: account routes are off")
            yield
            return
        supabase = Supabase(settings, transport)
        app.state.accounts = auth.Accounts(supabase, settings.login_min_seconds)
        yield
        await app.state.accounts.jobs.drain()
        await supabase.close()

    app = FastAPI(
        title="Workout Buddys API",
        version="0.1.0",
        lifespan=lifespan,
        # Interactive docs are a development aid; do not expose them in production.
        docs_url=None if settings.app_env == "production" else "/docs",
        redoc_url=None,
        openapi_url=None if settings.app_env == "production" else "/openapi.json",
    )
    app.include_router(auth.router)
    app.include_router(profiles.router)
    app.include_router(groups.router)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        # The default answer repeats the input, which can be a password or an invitation.
        details = [{key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()]
        return JSONResponse({"detail": details}, status_code=422)

    @app.exception_handler(SupabaseUnavailable)
    async def supabase_unavailable(request: Request, error: SupabaseUnavailable) -> JSONResponse:
        logging.getLogger("app").error("provider_unavailable (%s)", error)
        failure = auth.unavailable()
        return JSONResponse({"detail": failure.detail}, status_code=failure.status_code)

    @app.get("/health", response_model=HealthResponse, tags=["ops"])
    def health() -> HealthResponse:
        """Liveness check. Does not touch any external service."""
        return HealthResponse(status="ok", environment=settings.app_env)

    return app


app = create_app()
