import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from lastbridge.features.accounts.adapters.browser.views import overview
from lastbridge.features.accounts.domain.security import SESSION_SECONDS
from lastbridge.providers.metabrainz.oauth import TOKEN_VALUE, new_verifier
from lastbridge.shared.listening import ListenError
from lastbridge.transport.browser.dependencies import (
    COOKIE,
    LOGIN_CSRF,
    check_csrf,
    current_user,
    protected_form,
)
from lastbridge.transport.browser.rendering import Page, message, render
from lastbridge.transport.http.context import services
from lastbridge.transport.http.parameters import parameters

router = APIRouter()
CALLBACK = "/listenbrainz/callback"


@router.get("/login")
async def login_page(request: Request):
    csrf = secrets.token_urlsafe(32)
    response = render(
        "accounts/login.html", Page("Sign in", layout="auth"), token=csrf
    )
    response.set_cookie(
        LOGIN_CSRF,
        csrf,
        max_age=600,
        httponly=True,
        samesite="strict",
        secure=request.app.state.config.public_url.startswith("https:"),
    )
    return response


@router.post("/login")
async def login(request: Request):
    values = await parameters(request)
    check_csrf(
        request, values.get("csrf", ""), request.cookies.get(LOGIN_CSRF, "")
    )
    username, password = values.get("username", ""), values.get("password", "")
    if len(username) > 64 or len(password) > 256:
        raise HTTPException(400, "Invalid sign-in")
    async with services(request).password_limit:
        token = await run_in_threadpool(
            services(request).accounts.login,
            username,
            password,
            request.client.host if request.client else "unknown",
        )
    if token is None:
        return render(
            "accounts/login_failed.html", Page("Sign-in failed"), 401
        )
    old_token = request.cookies.get(COOKIE)
    if old_token:
        services(request).accounts.logout(old_token)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        COOKIE,
        token,
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=request.app.state.config.public_url.startswith("https:"),
    )
    response.delete_cookie(LOGIN_CSRF)
    return response


@router.post("/logout")
async def logout(request: Request):
    await protected_form(request)
    services(request).accounts.logout(request.cookies.get(COOKIE, ""))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE)
    return response


@router.post("/admin/users")
async def create_user(request: Request):
    user, values = await protected_form(request)
    if not user["admin"]:
        raise HTTPException(403, "Administrator required")
    try:
        async with services(request).password_limit:
            await run_in_threadpool(
                services(request).accounts.create_user,
                values.get("username", ""),
                values.get("password", ""),
            )
    except ValueError as error:
        return message(Page("Account not created"), str(error), 400, user=user)
    return message(
        Page("User created"),
        user=user,
        back_url="/",
        back_label="Back to your account",
    )


@router.post("/account/client-password")
async def client_password(request: Request):
    user, _ = await protected_form(request)
    if user["link_status"] != "linked":
        raise HTTPException(403, "Link ListenBrainz first")
    value = services(request).accounts.rotate_client_secret(user["id"])
    return render(
        "accounts/client_password.html",
        Page("Client password"),
        user=user,
        secret=value,
    )


def callback_url(request: Request) -> str:
    return request.app.state.config.public_url + CALLBACK


@router.post("/listenbrainz/link")
async def start_link(request: Request):
    user, _ = await protected_form(request)
    metabrainz = services(request).metabrainz
    if not metabrainz.configured:
        raise HTTPException(503, "ListenBrainz linking is not configured")
    verifier = new_verifier()
    state = services(request).accounts.start_link(user["token_hash"], verifier)
    return RedirectResponse(
        metabrainz.authorization_url(callback_url(request), state, verifier),
        status_code=303,
    )


def link_failed(user, status):
    return render(
        "accounts/link_failed.html", Page("Link failed"), status, user=user
    )


@router.get(CALLBACK)
async def callback(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "Sign in and start a new ListenBrainz link")
    values = await parameters(request)
    if "error" in values:
        # Denied on MetaBrainz; the flow expires or is replaced.
        return link_failed(user, 400)
    state, code = values.get("state", ""), values.get("code", "")
    metabrainz = services(request).metabrainz
    verifier = (
        services(request).accounts.claim_link(state, user["token_hash"])
        if len(state) == 43
        and TOKEN_VALUE.fullmatch(code)
        and metabrainz.configured
        else None
    )
    if verifier is None:
        raise HTTPException(400, "Invalid or expired link; start again")
    try:
        tokens = await metabrainz.exchange(
            code, callback_url(request), verifier
        )
        name = await metabrainz.userinfo(tokens["access"])
    except ListenError:
        return link_failed(user, 502)
    if not services(request).accounts.finish_link(
        user["token_hash"], name, tokens
    ):
        raise HTTPException(
            400, "Session expired; start a new ListenBrainz link"
        )
    services(request).sync.linked(user["id"])
    services(request).mixes.linked(user["id"])
    # Remove the code and state from the address bar immediately.
    return RedirectResponse("/", status_code=303)


@router.get("/")
async def account(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return render(
        "accounts/overview.html",
        Page("Your account", "/", "dashboard"),
        user=user,
        **overview(services(request), user),
    )
