from collections import Counter
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.db import get_db
from app.models import Draft, Job

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
templates.env.filters["chicago"] = lambda dt: (
    clock.to_chicago(dt).strftime("%Y-%m-%d %H:%M:%S %Z") if dt else ""
)


@router.get("/admin/queue")
def admin_queue(request: Request, db: Session = Depends(get_db)):
    jobs = db.scalars(select(Job).order_by(Job.id.desc()).limit(200)).all()
    drafts = db.scalars(select(Draft).order_by(Draft.created_at.desc(), Draft.id.desc())).all()
    return templates.TemplateResponse(
        request,
        "admin_queue.html",
        {
            "jobs": jobs,
            "drafts": drafts,
            "job_counts": sorted(Counter(j.status for j in jobs).items()),
            "draft_counts": sorted(Counter(d.status for d in drafts).items()),
        },
    )
