from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import COOKIE_NAME, get_current_user
from app.models import User

router = APIRouter(prefix="/api", tags=["session"])


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    role: str
    region: str
    backup_approver_id: Optional[str] = None


class SessionIn(BaseModel):
    user_id: str


@router.get("/users", response_model=List[UserOut])
def list_users(db: Session = Depends(get_db)):
    return db.scalars(select(User).order_by(User.id)).all()


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


@router.post("/session", response_model=UserOut)
def set_session(body: SessionIn, response: Response, db: Session = Depends(get_db)):
    user = db.get(User, body.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    response.set_cookie(COOKIE_NAME, user.id, httponly=True, samesite="lax")
    return user


@router.delete("/session", status_code=204)
def clear_session():
    resp = Response(status_code=204)
    resp.delete_cookie(COOKIE_NAME)
    return resp
