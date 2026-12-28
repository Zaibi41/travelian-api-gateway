"""Website > Pages and Branding: Super Admin only (legal text, logos, contact details). The public page text has no login."""

import re
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.db import site as store
from app.services import assets

router = APIRouter(prefix="/admin", tags=["website"])
public_router = APIRouter(prefix="/public/pages", tags=["public website"])
SuperAdmin = Annotated[BackOfficeUser, Depends(require_super_admin)]
PageSlug = Literal["about", "terms", "privacy", "refund"]
Slot = Literal["site_logo", "site_logo_dark", "favicon"]

ABOUT_FIELDS = ("tagline", "who", "services_intro", "service_flights", "service_groups", "service_hotels", "service_umrah",
                "why_booking", "why_support", "why_travel", "step_search", "step_select", "step_book", "step_travel", "cta")
FIELDS: dict[str, tuple[str, ...]] = {"about": ABOUT_FIELDS, "terms": ("body",), "privacy": ("body",), "refund": ("body",)}
#: Bookings record agreement to this exact wording, so the Terms must keep showing it.
GROUP_NOTICE = "{group-fare-notice}"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f‪-‮⁦-⁩]")


class SitePage(BaseModel):
    slug: PageSlug
    content: dict[str, str] | None = Field(description="null: the website shows its built-in text.")
    updated_at: datetime | None


class SitePageChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: dict[str, str]
    expected_updated_at: datetime | None = Field(None, description="updated_at of the version being edited.")


class SitePageReset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_updated_at: datetime | None = None


class PublicPage(BaseModel):
    content: dict[str, str] | None


class SiteContact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(max_length=24)
    whatsapp: str = Field(max_length=24)
    email: str = Field(max_length=254)
    tagline: str | None = Field(None, max_length=100, description="Under the name on Travelian's documents.")
    office_address: str | None = Field(None, max_length=200, description="In the footer of Travelian's documents.")

    @field_validator("tagline", "office_address")
    @classmethod
    def one_line(cls, value: str | None) -> str | None:
        return " ".join((value or "").split()) or None

    @field_validator("phone", "whatsapp")
    @classmethod
    def number(cls, value: str) -> str:
        value = " ".join(value.split())
        if not re.fullmatch(r"\+?[0-9][0-9 ()-]*", value) or not 8 <= len(re.sub(r"\D", "", value)) <= 15:
            raise ValueError("Enter a full number with country code, like +92 300 1234567.")
        return value

    @field_validator("email")
    @classmethod
    def address(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", value):
            raise ValueError("Enter a valid email address.")
        return value


class Branding(BaseModel):
    logo_url: str | None
    logo_dark_url: str | None
    favicon_url: str | None
    contact: SiteContact | None


class SiteImageChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_key: str = Field(min_length=5, max_length=300)


class SiteImage(BaseModel):
    slot: Slot
    asset_key: str
    url: str


def _clean(slug: str, content: dict[str, str]) -> dict[str, str]:
    if set(content) != set(FIELDS[slug]):
        raise HTTPException(422, "Send every text field of this page.")
    cleaned = {}
    for key, value in content.items():
        value = value.replace("\r\n", "\n").strip()
        limit = 50_000 if key == "body" else 1_000
        if not value:
            raise HTTPException(422, "Text can't be empty. Use Reset to default to get the original text back.")
        if len(value) > limit or _CONTROL.search(value):
            raise HTTPException(422, f"Use plain text, at most {limit:,} characters.")
        cleaned[key] = value
    if slug == "terms" and cleaned["body"].count(GROUP_NOTICE) != 1:
        raise HTTPException(422, f"Keep {GROUP_NOTICE} in the text once: bookings use that notice.")
    return cleaned


def branding() -> Branding:
    images = store.images()
    return Branding(logo_url=images.get("site_logo"), logo_dark_url=images.get("site_logo_dark"),
                    favicon_url=images.get("favicon"), contact=store.contact())


@router.get("/site-pages/{slug}", response_model=SitePage)
async def get_page(slug: PageSlug, viewer: SuperAdmin):
    return await run_in_threadpool(store.page, slug)


@router.put("/site-pages/{slug}", response_model=SitePage)
async def save_page(slug: PageSlug, body: SitePageChange, viewer: SuperAdmin):
    return await run_in_threadpool(store.save_page, viewer, slug, _clean(slug, body.content), body.expected_updated_at)


@router.post("/site-pages/{slug}/reset", response_model=SitePage)
async def reset_page(slug: PageSlug, body: SitePageReset, viewer: SuperAdmin):
    return await run_in_threadpool(store.save_page, viewer, slug, None, body.expected_updated_at)


@router.get("/site-branding", response_model=Branding)
async def get_branding(viewer: SuperAdmin):
    return await run_in_threadpool(branding)


@router.put("/site-branding/contact", response_model=Branding)
async def save_contact(body: SiteContact, viewer: SuperAdmin):
    await run_in_threadpool(store.save_contact, viewer, body.model_dump())
    return await run_in_threadpool(branding)


@router.delete("/site-branding/contact", response_model=Branding)
async def reset_contact(viewer: SuperAdmin):
    await run_in_threadpool(store.save_contact, viewer, None)
    return await run_in_threadpool(branding)


@router.put("/site-assets/{slot}", response_model=SiteImage)
async def set_site_asset(slot: Slot, body: SiteImageChange, viewer: SuperAdmin):
    """Point a site image (logo, white logo, favicon) at an uploaded image."""
    if not assets.valid_key(body.asset_key, slot):
        raise HTTPException(422, "Upload the image first, then save it.")
    url = assets.public_url(body.asset_key)
    if url is None:
        raise HTTPException(503, "Uploads aren't set up yet (S3 bucket and credentials).")
    await run_in_threadpool(store.save_image, viewer, slot, body.asset_key, url)
    return SiteImage(slot=slot, asset_key=body.asset_key, url=url)


@router.delete("/site-assets/{slot}", response_model=Branding)
async def reset_site_asset(slot: Slot, viewer: SuperAdmin):
    """Back to the website's built-in image."""
    await run_in_threadpool(store.save_image, viewer, slot, None, None)
    return await run_in_threadpool(branding)


@public_router.get("/{slug}", response_model=PublicPage)
async def public_page(slug: PageSlug, response: Response):
    response.headers["Cache-Control"] = "no-cache"
    return PublicPage(content=(await run_in_threadpool(store.page, slug))["content"])
