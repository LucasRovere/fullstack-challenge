from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routers import session, ui
from app.seed import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()  # create tables + idempotent seed
    yield


app = FastAPI(title="Ridgeline Quote Approvals", lifespan=lifespan)
app.include_router(session.router)
app.include_router(ui.router)


@app.get("/health")
def health():
    return {"status": "ok"}
