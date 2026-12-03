import uuid

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from app.api.deps import CurrentUser
from app.core.errors import COMMON_RESPONSES

router = APIRouter(prefix="/api", tags=["users"], responses=COMMON_RESPONSES)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    github_id: int
    login: str
    name: str | None
    email: str | None
    avatar_url: str | None


@router.get("/me", response_model=UserOut)
def read_me(user: CurrentUser) -> UserOut:
    """The authenticated user. Also exercises the whole web -> API auth chain."""
    return UserOut.model_validate(user)
