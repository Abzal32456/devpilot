import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import AppSettings, CurrentUser, DbSession, get_enqueue
from app.core.errors import COMMON_RESPONSES, ErrorResponse
from app.models import Repo
from app.services import repos as service

router = APIRouter(prefix="/api/repos", tags=["repos"], responses=COMMON_RESPONSES)

NOT_FOUND = {404: {"model": ErrorResponse, "description": "No such repository (or not yours)"}}
CONFLICT = {409: {"model": ErrorResponse, "description": "A scan is already in progress"}}
LIMITS = {
    429: {
        "model": ErrorResponse,
        "description": "repo_limit_reached | too_many_active_scans | sandbox_busy",
    },
    503: {"model": ErrorResponse, "description": "queue_unavailable: the scan was not started"},
}


class RepoCreate(BaseModel):
    url: str = Field(max_length=300, examples=["https://github.com/octocat/Hello-World"])


class RepoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    gh_owner: str
    gh_name: str
    status: str  # queued | cloning | analyzing | done | error
    scan_id: uuid.UUID | None
    error_code: str | None
    error: str | None
    warnings: list[Any]
    commit_sha: str | None
    default_branch: str | None
    file_count: int | None
    total_bytes: int | None
    scan_started_at: datetime | None
    scan_finished_at: datetime | None
    created_at: datetime


class RepoList(BaseModel):
    items: list[RepoOut]


Enqueue = Annotated[service.Enqueue, Depends(get_enqueue)]


@router.post(
    "", response_model=RepoOut, status_code=status.HTTP_202_ACCEPTED,
    responses={**CONFLICT, **LIMITS},
)
def create_repo(
    body: RepoCreate, user: CurrentUser, db: DbSession, settings: AppSettings, enqueue: Enqueue
) -> Repo:
    """Add a public GitHub repository and start scanning it. Submitting a URL you already have is a
    rescan (same rules as `POST /api/repos/{id}/scan`). 202: the scan is queued, poll the repo."""
    return service.submit_url(db, user, body.url, settings, enqueue)


@router.get("", response_model=RepoList)
def list_repos(user: CurrentUser, db: DbSession) -> RepoList:
    return RepoList(items=[RepoOut.model_validate(r) for r in service.list_owned(db, user)])


@router.get("/{repo_id}", response_model=RepoOut, responses=NOT_FOUND)
def read_repo(repo_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Repo:
    return service.get_owned(db, user, repo_id)


@router.post(
    "/{repo_id}/scan", response_model=RepoOut, status_code=status.HTTP_202_ACCEPTED,
    responses={**NOT_FOUND, **CONFLICT, **LIMITS},
)
def rescan_repo(
    repo_id: uuid.UUID, user: CurrentUser, db: DbSession, settings: AppSettings, enqueue: Enqueue
) -> Repo:
    repo = service.get_owned(db, user, repo_id)
    return service.start_scan(db, repo, settings, enqueue)


@router.delete(
    "/{repo_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response,
    responses={**NOT_FOUND, **CONFLICT},
)
def delete_repo(repo_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Response:
    service.delete_repo(db, service.get_owned(db, user, repo_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
