from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings
from app.routers import admin, audit, drafts, quotes, quotes_api, session, ui
from app.seed import init_db
from app.worker import build_worker


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()  # create tables + idempotent seed
    worker = build_worker() if get_settings().worker_enabled else None
    if worker:
        worker.start()
    try:
        yield
    finally:
        if worker:
            worker.stop()


app = FastAPI(title="Ridgeline Quote Approvals", lifespan=lifespan)
app.include_router(session.router)
app.include_router(ui.router)
app.include_router(drafts.router)
app.include_router(admin.router)
app.include_router(quotes.router)
app.include_router(quotes_api.router)
app.include_router(audit.api_router)
app.include_router(audit.page_router)


@app.get("/health")
def health():
    return {"status": "ok"}
