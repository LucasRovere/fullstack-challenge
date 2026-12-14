from collections import Counter

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditEvent, Draft, Job
from app.web import load_nav, templates  # noqa: F401

router = APIRouter(include_in_schema=False, dependencies=[Depends(load_nav)])


@router.get("/admin/queue")
def admin_queue(request: Request, db: Session = Depends(get_db)):
    jobs = db.scalars(select(Job).order_by(Job.id.desc()).limit(200)).all()
    drafts = db.scalars(select(Draft).order_by(Draft.created_at.desc(), Draft.id.desc())).all()
    failures = db.scalars(
        select(AuditEvent).where(AuditEvent.action.in_(("job.failed", "job.dead", "draft.failed")))
        .order_by(AuditEvent.id.desc()).limit(50)
    ).all()
    return templates.TemplateResponse(
        request,
        "admin_queue.html",
        {
            "jobs": jobs,
            "failures": failures,
            "drafts": drafts,
            "job_counts": sorted(Counter(j.status for j in jobs).items()),
            "draft_counts": sorted(Counter(d.status for d in drafts).items()),
        },
    )
