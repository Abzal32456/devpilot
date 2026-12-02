from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import TokenClaims
from app.models.user import User


def _get_by_github_id(db: Session, github_id: int) -> User | None:
    return db.scalar(select(User).where(User.github_id == github_id))


def upsert_user(db: Session, claims: TokenClaims) -> User:
    """Create the user on first sight, otherwise refresh profile fields that changed.

    Portable (no dialect-specific ON CONFLICT) and safe under a concurrent first request:
    the loser of the race hits the unique constraint and re-reads the winner's row.
    """
    user = _get_by_github_id(db, claims.github_id)
    if user is None:
        user = User(
            github_id=claims.github_id,
            login=claims.login,
            name=claims.name,
            email=claims.email,
            avatar_url=claims.avatar_url,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = _get_by_github_id(db, claims.github_id)
            if existing is None:
                raise
            return existing
        return user

    changed = False
    for field in ("login", "name", "email", "avatar_url"):
        new_value = getattr(claims, field)
        if getattr(user, field) != new_value:
            setattr(user, field, new_value)
            changed = True
    if changed:
        db.commit()
    return user
