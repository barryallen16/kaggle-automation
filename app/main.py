import asyncio
import logging
import os
import secrets
import shutil
from contextlib import asynccontextmanager
from urllib.parse import quote

import auth
import config
from config import APP_AUTH_TOKEN, BASE_DIR, is_celery_enabled
from database import init_db
from fastapi import FastAPI, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from routers import (
    accounts,
    distributed,
    files,
    kernels,
    logs,
    ops,
    runs,
    settings,
    tasks,
)
from services.account_manager import AccountManager
from services.redis_client import get_redis, reset_redis_client
from services.session_monitor import SessionMonitor

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Kaggle Automation Backend...")
    init_db()

    if not APP_AUTH_TOKEN:
        logger.warning(
            "APP_AUTH_TOKEN is NOT set - the dashboard API is UNAUTHENTICATED. "
            "Set it in .env before exposing this service beyond localhost."
        )

    try:
        await AccountManager.initialize_from_env()
    except Exception as e:
        logger.warning(f"Account auto-initialization error: {e}")

    run_monitor = not (is_celery_enabled() and config.CELERY_MONITOR)
    if run_monitor:
        await SessionMonitor.start()

    yield

    logger.info("Shutting down Kaggle Automation Backend...")
    if run_monitor:
        await SessionMonitor.stop()
    reset_redis_client()


app = FastAPI(
    title="Kaggle Multi-Account Automation Platform",
    description="Centralized dashboard and API for managing multiple Kaggle accounts, streaming outputs, trial runs, and distributed workloads.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(accounts.router)
app.include_router(runs.router)
app.include_router(distributed.router)
app.include_router(logs.router)
app.include_router(files.router)
app.include_router(settings.router)
app.include_router(kernels.router)
app.include_router(ops.router)
app.include_router(tasks.router)

static_dir = BASE_DIR / "app" / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

templates_dir = BASE_DIR / "app" / "templates"
templates_dir.mkdir(parents=True, exist_ok=True)
jinja_env = Environment(loader=FileSystemLoader(str(templates_dir)))


@app.get("/", response_class=HTMLResponse)
async def serve_index(request: Request):
    template = jinja_env.get_template("index.html")
    return template.render(auth_enabled=bool(APP_AUTH_TOKEN))


@app.get("/api/health")
async def health_check():
    from config import KAGGLE_CLI_PATH

    cli_available = os.path.exists(KAGGLE_CLI_PATH) or bool(shutil.which("kaggle"))
    redis_connected = False
    r = get_redis()
    if r is not None:
        try:
            redis_connected = bool(r.ping())
        except Exception:
            redis_connected = False
    return {
        "status": "ok",
        "service": "kaggle-nb-automation",
        "cli_available": cli_available,
        "auth_enabled": bool(APP_AUTH_TOKEN),
        "celery_enabled": is_celery_enabled(),
        "celery_monitor": config.CELERY_MONITOR,
        "redis_connected": redis_connected,
    }


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request, error: str = ""):
    if not APP_AUTH_TOKEN:
        return RedirectResponse("/")
    if auth.is_request_authenticated(request, APP_AUTH_TOKEN):
        next_url = request.query_params.get("next") or "/"
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"
        return RedirectResponse(next_url, status_code=303)
    template = jinja_env.get_template("login.html")
    return template.render(error=error)


@app.post("/login", include_in_schema=False)
async def login_submit(request: Request, access_token: str = Form(...)):
    if not APP_AUTH_TOKEN:
        return RedirectResponse("/")
    if not secrets.compare_digest(
        access_token.strip().encode("utf-8"), APP_AUTH_TOKEN.encode("utf-8")
    ):
        await asyncio.sleep(0.6)
        return RedirectResponse("/login?error=Invalid+access+token", status_code=303)

    next_url = request.query_params.get("next") or "/"
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"

    response = RedirectResponse(next_url, status_code=303)
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=auth.create_session_cookie_value(APP_AUTH_TOKEN),
        max_age=auth.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return response


@app.post("/logout", include_in_schema=False)
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.set_cookie(**auth.clear_session_cookie())
    return response


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if (
        APP_AUTH_TOKEN
        and not auth.should_skip_path(request.url.path)
        and not auth.is_request_authenticated(request, APP_AUTH_TOKEN)
    ):
        if request.url.path.startswith("/api/"):
            response = JSONResponse(
                status_code=401, content={"detail": "Not authenticated"}
            )
        else:
            next_target = request.url.path + (
                f"?{request.url.query}" if request.url.query else ""
            )
            login_url = f"/login?next={quote(next_target, safe='/')}"
            response = RedirectResponse(login_url, status_code=303)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    response = await call_next(request)

    if not request.url.path.startswith("/static"):
        response.headers.setdefault("Cache-Control", "no-store")

    return response
