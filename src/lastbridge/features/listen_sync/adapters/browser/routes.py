from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from lastbridge.features.listen_sync.adapters.browser.views import sync_view
from lastbridge.transport.browser.dependencies import (
    current_user,
    protected_form,
)
from lastbridge.transport.browser.rendering import Page, render
from lastbridge.transport.http.context import services

router = APIRouter()


@router.get("/listenbrainz/sync")
async def sync_page(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return render(
        "listen_sync/index.html",
        Page("ListenBrainz sync", "/listenbrainz/sync", "dashboard"),
        user=user,
        **sync_view(services(request).sync, user),
    )


@router.post("/listenbrainz/sync/{action}")
async def sync_action(request: Request, action: str):
    user, _ = await protected_form(request)
    if action != "pause" and user["link_status"] != "linked":
        raise HTTPException(403, "Link ListenBrainz first")
    try:
        services(request).sync.control(user["id"], action)
    except ValueError:
        raise HTTPException(400, "Unknown sync action") from None
    return RedirectResponse("/listenbrainz/sync", status_code=303)
