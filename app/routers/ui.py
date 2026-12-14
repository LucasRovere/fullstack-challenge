from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import COOKIE_NAME, get_current_user_optional
from app.models import User

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


@router.get("/")
def index(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if user is None:
        users = db.scalars(select(User).order_by(User.id)).all()
        return templates.TemplateResponse(request, "select_user.html", {"users": users})
    return templates.TemplateResponse(request, "home.html", {"user": user})


@router.post("/login")
def login(user_id: str = Form(...), db: Session = Depends(get_db)):
    resp = RedirectResponse("/", status_code=303)
    if db.get(User, user_id) is not None:
        resp.set_cookie(COOKIE_NAME, user_id, httponly=True, samesite="lax")
    return resp


@router.get("/switch")
def switch_user():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp
