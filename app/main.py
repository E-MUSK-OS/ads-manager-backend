from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.database import engine, Base
import logging

logging.basicConfig(level=logging.INFO)

from contextlib import asynccontextmanager
import asyncio
import os
import re
from urllib.parse import urlsplit


async def _pending_reports_poller_loop() -> None:
    """Periodically polls awaiting Amazon Ads reports across active accounts without blocking HTTP."""
    from sqlalchemy import select
    from app.database import AsyncSessionLocal
    from app.models.ads_account import AdsAccount
    from app.models.sync_run import SyncRun
    from app.providers.ads.amazon_provider import AmazonAdsProvider

    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                runs = (
                    await db.execute(
                        select(SyncRun)
                        .where(
                            SyncRun.status == "awaiting_reports",
                            SyncRun.pending_reports.isnot(None),
                        )
                        .order_by(SyncRun.started_at.desc())
                    )
                ).scalars().all()
                for sr in runs:
                    acc = (
                        await db.execute(select(AdsAccount).where(AdsAccount.id == sr.ads_account_id))
                    ).scalars().first()
                    if not acc or not acc.is_active or not acc.refresh_token_encrypted:
                        continue
                    try:
                        res = await AmazonAdsProvider(db).poll_and_ingest_pending_reports(acc, sr)
                        if (res.get("ingested_rows") or 0) > 0:
                            from app.recommendations.engine import run_engine
                            await run_engine(db, acc, trigger="sync")
                    except Exception as exc:
                        logging.warning("Background report poll failed for account %s: %s", sr.ads_account_id, exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logging.warning("Pending reports poller iteration error: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    poller_task = None
    if os.getenv("DISABLE_BG_POLLER", "").lower() not in ("1", "true", "yes") and "PYTEST_CURRENT_TEST" not in os.environ:
        poller_task = asyncio.create_task(_pending_reports_poller_loop())
    try:
        yield
    finally:
        if poller_task is not None:
            poller_task.cancel()
            try:
                await poller_task
            except asyncio.CancelledError:
                pass

app = FastAPI(title="Amazon Ads Management Platform API", lifespan=lifespan)

from app.config import settings


def _build_cors_origins() -> list[str]:
    candidates = [
        o.strip()
        for raw in (settings.FRONTEND_URL, settings.FRONTEND_BASE_URL or "")
        for o in raw.split(",")
        if o.strip()
    ]
    if settings.ENVIRONMENT.lower() == "production":
        candidates.extend(["https://netuadvertise.io", "https://www.netuadvertise.io"])

    normalized: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        parsed = urlsplit(item)
        origin = (
            f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
            if parsed.scheme and parsed.netloc
            else item.rstrip("/")
        )
        if origin and origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return normalized


origins = _build_cors_origins()
ALLOW_ORIGIN_REGEX = r"https://ads-manager-frontend(?:-[a-z0-9-]+)?\.vercel\.app"
_ORIGIN_PATTERN = re.compile(ALLOW_ORIGIN_REGEX)


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return False
    return origin in origins or bool(_ORIGIN_PATTERN.fullmatch(origin))


app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=ALLOW_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi import Request
from fastapi.responses import JSONResponse
import traceback
from app.core.exceptions import ServiceValidationError

from fastapi.exceptions import RequestValidationError

from fastapi import HTTPException
from app.routers.amazon_ads import AmazonAdsException


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin")
    if origin and _is_allowed_origin(origin):
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


@app.exception_handler(AmazonAdsException)
async def amazon_ads_exception_handler(request: Request, exc: AmazonAdsException):
    headers = _cors_headers(request)
    return JSONResponse(
        status_code=exc.status_code,
        content={"success": False, "message": exc.message, "code": exc.code},
        headers=headers,
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    headers = _cors_headers(request)
    path = request.url.path
    if path.startswith("/amazon-ads") or path.startswith("/api/v1/amazon-ads"):
        code = "UNAUTHORIZED" if exc.status_code in (401, 403) else (
            "VALIDATION_ERROR" if exc.status_code in (400, 422) else (
                "NOT_CONNECTED" if exc.status_code == 409 else "INTERNAL_ERROR"
            )
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "message": str(exc.detail), "code": code},
            headers=headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=headers,
    )

@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = err.get("loc", [])
        field = ".".join(str(x) for x in loc[1:]) if len(loc) > 1 else str(loc[0]) if loc else ""
        errors.append({"field": field, "message": str(err.get("msg", "Invalid value"))})
    headers = _cors_headers(request)
    path = request.url.path
    if path.startswith("/amazon-ads") or path.startswith("/api/v1/amazon-ads"):
        return JSONResponse(
            status_code=400,
            content={"success": False, "message": "Invalid request parameters", "code": "VALIDATION_ERROR"},
            headers=headers,
        )
    return JSONResponse(
        status_code=422,
        content={"detail": errors},
        headers=headers
    )

@app.exception_handler(ServiceValidationError)
async def service_validation_exception_handler(request: Request, exc: ServiceValidationError):
    headers = _cors_headers(request)
    return JSONResponse(
        status_code=422,
        content={"detail": exc.errors},
        headers=headers
    )

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logging.error("Unhandled error on %s %s\n%s", request.method, request.url, traceback.format_exc())
    headers = _cors_headers(request)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
        headers=headers
    )

from app.routers import auth, ads_accounts, hourly, campaigns, ad_groups, keywords, search_terms, products, recommendation_rules, recommendations, contact, amazon_ads

app.include_router(auth.router)
app.include_router(ads_accounts.router)
app.include_router(hourly.router)
app.include_router(campaigns.router)
app.include_router(ad_groups.router)
app.include_router(keywords.router)
app.include_router(search_terms.router)
app.include_router(products.router)
app.include_router(recommendation_rules.router)
app.include_router(recommendations.router)
app.include_router(contact.router)
app.include_router(amazon_ads.router, prefix="/amazon-ads")
app.include_router(amazon_ads.router, prefix="/api/v1/amazon-ads")
# Startup event removed

@app.get("/")
async def root():
    return {"status": "ok", "service": "Netuads API"}


@app.get("/health")
async def health_check():
    return {"status": "ok"}
