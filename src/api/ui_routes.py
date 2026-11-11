"""Serve the native local task console.

The UI is static HTML/CSS/JS with no build step.  It contains no server-side
template interpolation: every task, trace, path and diff value is fetched from
the JSON API and inserted with ``textContent`` by the browser, so repository
content cannot inject markup into the page.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

WEB_ROOT = Path(__file__).resolve().parents[1] / "web"

_UI_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

router = APIRouter(include_in_schema=False)


@router.get("/ui")
def ui_redirect() -> RedirectResponse:
    return RedirectResponse(url="/ui/", status_code=307)


@router.get("/ui/", response_class=HTMLResponse)
def ui_index() -> HTMLResponse:
    return HTMLResponse(
        (WEB_ROOT / "index.html").read_text(encoding="utf-8"),
        headers=_UI_HEADERS,
    )
