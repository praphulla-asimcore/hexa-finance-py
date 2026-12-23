import logging

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.exceptions import HTTPException
from fastapi.templating import Jinja2Templates
from pathlib import Path

from app.config import PUBLIC_DIR, TEMPLATES_DIR
from app.deps import try_get_user
from app.routers import auth, users, payroll_cases, consultants, accounts, admin, journal_history, pages, statutory, ingest, ap, ap_payments, ap_recurring, ap_pr, ap_approvers, ap_inbox, ap_drafts
from app.jobs import aria_sync, hexaflow_events_sync, ap_daily

# Surface app logs (email send/fail, approval-token errors) in the Vercel
# function console. Without this only WARNING+ reaches stderr by default, so
# the INFO "Email sent" confirmations would be invisible when debugging.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="Hexa Finance", docs_url=None, redoc_url=None)

# Mount all routers
app.include_router(pages.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(payroll_cases.router)
app.include_router(consultants.router)
app.include_router(accounts.router)
app.include_router(admin.router)
app.include_router(journal_history.router)
app.include_router(statutory.router)
app.include_router(ingest.router)
app.include_router(ap_payments.router)  # before ap: /ap/payments is not an AP request id
app.include_router(ap_recurring.router)  # before ap: /ap/recurring likewise
app.include_router(ap_pr.router)  # before ap: /ap/pr likewise
app.include_router(ap_approvers.router)  # before ap: /ap/approvers likewise
app.include_router(ap_inbox.router)  # before ap: /ap/inbox likewise
app.include_router(ap_drafts.router)
app.include_router(ap.router)
app.include_router(aria_sync.router)
app.include_router(ap_daily.router)
app.include_router(hexaflow_events_sync.router)

# AP preparers (people across the company who raise vendor bills) see the AP
# module only — never payroll, CSI or consultant data.
_AP_PREPARER_PATHS = ("/ap", "/api/ap/", "/settings", "/login", "/logout", "/accept-invite", "/api/auth/",
                      "/css/", "/hexa-logo.png", "/api/health")


def _ap_tables_missing(request: Request, exc: Exception):
    """The AP module's tables (db/ap_bills.sql) are not in the database yet:
    say so instead of a bare 500."""
    msg = ("The Vendor Bills module is not set up yet: its database tables are missing. "
           "Run db/ap_bills.sql (and db/ap_inbox.sql for the AP Inbox) on the database, then reload.")
    logging.getLogger("hexa").error("Missing table or column on %s: %s", request.url.path, exc)
    if not (request.url.path.startswith(("/ap", "/api/ap/", "/api/jobs/ap-daily", "/api/jobs/ap-inbox"))):
        return Response("Internal Server Error", status_code=500)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": msg, "errors": [msg]}, status_code=503)
    return HTMLResponse(f"<div style='padding:40px;font-family:sans-serif'><h2>Vendor Bills</h2><p>{msg}</p></div>",
                        status_code=503)


try:
    import psycopg
    app.add_exception_handler(psycopg.errors.UndefinedTable, _ap_tables_missing)
    app.add_exception_handler(psycopg.errors.UndefinedColumn, _ap_tables_missing)
except ImportError:
    pass

@app.middleware("http")
async def _ap_preparer_scope(request: Request, call_next):
    user = try_get_user(request)
    path = request.url.path
    if (user and user.get("role") == "ap_preparer"
            and not any(path == p or path.startswith(p if p.endswith("/") else p + "/") or path == p
                        for p in _AP_PREPARER_PATHS)):
        if path.startswith("/api/"):
            return Response(status_code=403, content="AP preparers can only use the Vendor Bills module")
        return RedirectResponse("/ap", status_code=302)
    return await call_next(request)


# --- Static assets served via Python (reliable in Vercel serverless) ---

_CSS_DIR = PUBLIC_DIR / "css"
_LOGO_PATH = Path(__file__).parent.parent / "hexa-logo.png"


@app.get("/css/{filename:path}")
async def serve_css(filename: str):
    f = _CSS_DIR / filename
    if not f.exists() or f.suffix != ".css":
        return Response(status_code=404)
    return Response(content=f.read_bytes(), media_type="text/css",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/hexa-logo.png")
async def serve_logo():
    if _LOGO_PATH.exists():
        return Response(content=_LOGO_PATH.read_bytes(), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=404)


# --- App infrastructure ---

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 401:
        from fastapi.responses import HTMLResponse
        if request.headers.get("HX-Request"):
            return HTMLResponse("", status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=302)
    # error.html extends base.html, whose sidebar/nav reference `user.role`
    # unconditionally — omitting it here isn't "no user", it's a second crash
    # (UndefinedError) that replaces a real error page with a blank one,
    # right when a preparer most needs to see what went wrong.
    return templates.TemplateResponse(request, "error.html",
                                      {"status_code": exc.status_code, "detail": exc.detail,
                                       "user": try_get_user(request) or {}},
                                      status_code=exc.status_code)


@app.get("/api/health")
async def health():
    from fastapi.responses import JSONResponse
    return JSONResponse({"status": "ok", "stack": "python-fastapi"})
