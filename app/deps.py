from typing import Optional

from fastapi import Cookie, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User

COOKIE_NAME = "user_id"


def get_current_user_optional(
    user_id: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Current user from the cookie, or None if absent/unknown."""
    if not user_id:
        return None
    return db.get(User, user_id)


def get_current_user(user: Optional[User] = Depends(get_current_user_optional)) -> User:
    """Current user; 401 if none selected."""
    if user is None:
        raise HTTPException(status_code=401, detail="No user selected")
    return user
