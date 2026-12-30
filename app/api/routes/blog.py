# Issues opened by the owner are fixed by Claude (.github/workflows/claude-issues.yml).
"""Blog (Website > Blog) and the public articles. Replaces the legacy /content/blog-posts API.

Admin routes: back office, and the Website module (app.core.modules): view to read, edit to change. No delete.
Public routes: published posts only, no login, no author or internal IDs.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser, require_back_office
from app.db import blog as store
from app.services import assets

router = APIRouter(prefix="/admin/blog", tags=["blog"])
public_router = APIRouter(prefix="/public/blog", tags=["public website"])
Editor = Annotated[BackOfficeUser, Depends(require_back_office)]
Status = Literal["draft", "published"]


class BlogPostInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=160)
    summary: str = Field(max_length=400)
    content: str = Field(max_length=50_000, description="Plain text; blank lines separate paragraphs.")
    cover_key: str | None = Field(None, max_length=300)
    status: Status

    @field_validator("title", "summary")
    @classmethod
    def one_line(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("This field is required.")
        return value

    @field_validator("content")
    @classmethod
    def text(cls, value: str) -> str:
        value = value.replace("\r\n", "\n").replace("\x00", "").strip()
        if not value:
            raise ValueError("This field is required.")
        return value

    @field_validator("cover_key")
    @classmethod
    def cover(cls, value: str | None) -> str | None:
        if value is not None and not assets.valid_key(value, "blog_cover"):
            raise ValueError("Upload the cover image first, then save.")
        return value


class BlogPostUpdate(BlogPostInput):
    expected_revision: int = Field(ge=1)


class BlogPostView(BaseModel):
    id: str
    slug: str
    title: str
    summary: str
    content: str
    cover_key: str | None
    cover_url: str | None
    status: Status
    revision: int
    published_at: datetime | None
    created_at: datetime
    updated_at: datetime


class BlogPostList(BaseModel):
    items: list[BlogPostView]


class PublicArticleSummary(BaseModel):
    slug: str
    title: str
    summary: str
    cover_url: str | None
    published_at: datetime


class PublicArticle(PublicArticleSummary):
    content: str


class PublicArticleList(BaseModel):
    items: list[PublicArticleSummary]


class CoverUploadRequest(BaseModel):
    content_type: Literal["image/png", "image/jpeg", "image/webp"]


class CoverUpload(BaseModel):
    url: str
    fields: dict[str, str]
    asset_key: str
    public_url: str | None = None
    max_bytes: int


def _view(row: dict) -> BlogPostView:
    return BlogPostView(**row, cover_url=assets.public_url(row["cover_key"]))


def _public(row: dict) -> dict:
    return {**row, "cover_url": assets.public_url(row["cover_key"])}


@router.get("", response_model=BlogPostList)
async def list_posts(viewer: Editor):
    return BlogPostList(items=[_view(row) for row in await run_in_threadpool(store.list_posts)])


@router.post("", response_model=BlogPostView, status_code=201)
async def create_post(body: BlogPostInput, viewer: Editor):
    return _view(await run_in_threadpool(store.create, viewer, body))


@router.post("/uploads", response_model=CoverUpload, responses={503: {"description": "S3 not set up."}})
async def sign_cover(body: CoverUploadRequest, viewer: Editor):
    """A one-time S3 upload for a cover image (PNG, JPEG or WebP, 2 MB at most)."""
    try:
        signed = await run_in_threadpool(assets.sign_upload, "blog_cover", body.content_type)
    except assets.AssetsError as error:
        raise HTTPException(error.status, error.message) from None
    return CoverUpload(url=signed.url, fields=signed.fields, asset_key=signed.asset_key, public_url=signed.public_url,
                       max_bytes=signed.max_bytes)


@router.put("/{post_id}", response_model=BlogPostView)
async def update_post(post_id: UUID, body: BlogPostUpdate, viewer: Editor):
    return _view(await run_in_threadpool(store.update, viewer, str(post_id), body))


@router.post("/{post_id}/unpublish", response_model=BlogPostView)
async def unpublish_post(post_id: UUID, viewer: Editor):
    """Takes the article off the website. The post stays in the list as a draft."""
    return _view(await run_in_threadpool(store.unpublish, viewer, str(post_id)))


@public_router.get("", response_model=PublicArticleList)
async def public_articles():
    rows = await run_in_threadpool(store.list_posts, True)
    return PublicArticleList(items=[PublicArticleSummary.model_validate(_public(row)) for row in rows])


@public_router.get("/{slug}", response_model=PublicArticle)
async def public_article(slug: str):
    return PublicArticle.model_validate(_public(await run_in_threadpool(store.published, slug)))
