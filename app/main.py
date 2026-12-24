from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse

from app.database import init_db
from app.routes.posts import router as posts_router
from app.routes.publishing import router as publishing_router
from app.routes.variants import router as variants_router
from app.services.posts import PostNotFoundError
from fastapi.staticfiles import StaticFiles
from app.routes.health import router as health_router
from app.request_logging import RequestLoggingMiddleware
from app.routes.oauth import router as oauth_router
from app.routes.accounts import router as accounts_router
from app.config import OperatorSettings
from app.security.operator_auth import OperatorAuthMiddleware
from app.security.auth_throttle import AuthFailureThrottle

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


async def handle_missing_post(request: Request, error: PostNotFoundError):
    return JSONResponse(
        status_code=404,
        content={"detail": str(error)},
    )

STATIC_DIR = Path(__file__).resolve().parent / "static"

def dashboard():
    return FileResponse(STATIC_DIR / "dashboard.html")


def create_app(
    *, operator_settings: OperatorSettings | None = None,
    auth_throttle: AuthFailureThrottle | None = None,
) -> FastAPI:
    application = FastAPI(lifespan=lifespan)
    application.add_middleware(
        OperatorAuthMiddleware, settings=operator_settings, throttle=auth_throttle,
    )
    # Log authentication failures too, without logging credentials.
    application.add_middleware(RequestLoggingMiddleware)
    for router in (
        posts_router, variants_router, publishing_router,
        health_router, oauth_router, accounts_router,
    ):
        application.include_router(router)
    application.add_exception_handler(PostNotFoundError, handle_missing_post)
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    application.add_api_route("/dashboard", dashboard, include_in_schema=False)
    return application


app = create_app()
