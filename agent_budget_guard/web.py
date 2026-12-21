"""Local aggregate usage dashboard backed by the Codex usage ledger."""

from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import sqlite3
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from agent_budget_guard.budget import (
    DEFAULT_CONFIG_FILE,
    calculate_token_budget_status,
    load_monthly_budget,
    monthly_token_usage,
)
from agent_budget_guard.codex_reader import (
    DEFAULT_CODEX_SESSIONS,
    DEFAULT_IMPORT_DB,
    import_codex_usage,
    load_codex_usage_daily,
    load_codex_usage_totals,
)
from agent_budget_guard.dashboard import total_tokens
from agent_budget_guard.hosted_db import migrate as migrate_hosted_db, connect as connect_hosted_db
from agent_budget_guard.hosted_auth import (
    CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, SESSION_HOURS, create_session,
    authenticated_user, clear_account_rate_limit, current_user, csrf_valid, normalize_email, rate_limited,
    session_is_expired, token_hash, verify_password, utcnow,
)
from agent_budget_guard.hosted_usage import load_user_usage_summary
from agent_budget_guard.hosted_usage import import_user_usage_bundle, set_user_monthly_budget
from agent_budget_guard.usage_bundle import BundleValidationError, MAX_BUNDLE_BYTES, parse_usage_bundle, IMPORT_SOURCE
from argon2 import PasswordHasher
import secrets


def _demo_dashboard_data() -> dict:
    """Return fixed synthetic aggregates without consulting any local data source."""
    today = datetime.now(timezone.utc).date()
    samples = [(0, 18400, 4200), (1, 12600, 3100), (2, 9200, 2400)]
    # The dates only label illustrative bars; the token values are synthetic.
    daily = [
        {"date": (today - timedelta(days=offset)).isoformat(),
         "input": inputs, "cached_input": inputs // 4, "output": outputs, "records": 4 - offset}
        for offset, inputs, outputs in samples
    ]
    daily.reverse()
    return {
        "demo": True,
        "data_label": "Synthetic sample usage · not real account data",
        "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": 9,
        "tokens": {"input": 40200, "cached_input": 10050, "output": 9700},
        "budget": {"used": 49900, "budget": 100000, "remaining": 50100,
                   "percentage": 49.9, "warning": False, "exceeded": False},
        "daily": daily,
        "daily_available": True,
    }


def _dashboard_data(database: Path, config_file: Path) -> dict:
    totals, event_count = load_codex_usage_totals(database)
    input_total, cached_total, output_total = total_tokens(totals)
    today = datetime.now(timezone.utc).date()
    daily = load_codex_usage_daily(database, limit=7, end_date=today)
    if not event_count:
        daily = [] if daily is not None else None
    elif daily is not None:
        daily = list(reversed(daily))
    budget = load_monthly_budget(config_file)
    budget_data = None
    if budget is not None:
        budget_data = calculate_token_budget_status(monthly_token_usage(database), budget)
    return {
        "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": event_count,
        "tokens": {"input": input_total, "cached_input": cached_total, "output": output_total},
        "budget": budget_data,
        "daily": [
            {"date": day, "input": inputs, "cached_input": cached, "output": outputs, "records": count}
            for day, inputs, cached, outputs, count in (daily or [])
        ],
        "daily_available": daily is not None,
    }


def create_app(
    database: Path = DEFAULT_IMPORT_DB,
    config_file: Path = DEFAULT_CONFIG_FILE,
    sessions_dir: Path = DEFAULT_CODEX_SESSIONS,
    demo: Optional[bool] = None,
    hosted_mode: bool = False,
    hosted_database: Optional[Path] = None,
) -> FastAPI:
    """Create a local dashboard app with explicit data paths."""
    demo_mode = (hosted_mode or (os.environ.get("AGENT_BUDGET_GUARD_DEMO", "").strip().lower() == "true" if demo is None else demo))
    app = FastAPI(title="Agent Budget Guard", docs_url=None, redoc_url=None)
    app.state.demo_mode = demo_mode
    app.state.hosted_mode = hosted_mode
    app.state.hosted_database = hosted_database
    secure_cookies = os.environ.get(
        "AGENT_BUDGET_GUARD_COOKIE_SECURE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}
    if hosted_mode:
        if hosted_database is None:
            raise ValueError("hosted_database is required when hosted_mode is enabled")
        migrate_hosted_db(hosted_database)

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        if hosted_mode:
            return HTMLResponse(_LANDING_PAGE)
        page = _PAGE.replace("__DEMO_MODE__", "true" if demo_mode else "false")
        page = page.replace("__DATA_SOURCE__", "DEMO · synthetic usage" if demo_mode else "Local usage")
        if demo_mode:
            page = page.replace('__SYNC_BUTTON__', '')
        else:
            page = page.replace('__SYNC_BUTTON__', '<button class="button primary" id="sync">Sync Codex usage</button>')
        page = page.replace('__LOGOUT_BUTTON__', '')
        return HTMLResponse(page)

    @app.get("/api/dashboard")
    def dashboard_data() -> JSONResponse:
        """Return safe aggregate data only; never expose ledger rows."""
        if demo_mode:
            return JSONResponse(_demo_dashboard_data())
        if hosted_mode:
            return JSONResponse({"message": "Sign in to access a personal dashboard."}, status_code=401)
        return JSONResponse(_dashboard_data(database, config_file))

    @app.post("/api/sync")
    def sync_codex_usage() -> JSONResponse:
        """Run the existing deduplicating importer on explicit user request."""
        if demo_mode or hosted_mode:
            return JSONResponse({"ok": False, "message": "Sync is disabled in demo mode."}, status_code=403)
        try:
            _totals, record_count, imported = import_codex_usage(sessions_dir, database)
            return JSONResponse({
                "ok": True,
                "imported": imported,
                "records": record_count,
                "dashboard": _dashboard_data(database, config_file),
            })
        except (OSError, ValueError, sqlite3.Error) as error:
            return JSONResponse({"ok": False, "message": str(error)}, status_code=500)

    if hosted_mode:
        @app.get("/login", response_class=HTMLResponse)
        def login_page() -> HTMLResponse:
            return HTMLResponse(_AUTH_PAGE.replace("__MODE__", "login"))

        @app.get("/signup", response_class=HTMLResponse)
        def signup_page() -> HTMLResponse:
            return HTMLResponse(_AUTH_PAGE.replace("__MODE__", "signup"))

        @app.get("/dashboard", response_class=HTMLResponse)
        def private_dashboard(request: Request) -> HTMLResponse:
            user = authenticated_user(request, hosted_database)
            if not user:
                return RedirectResponse("/login?next=/dashboard", status_code=303)
            page = _PAGE.replace("__DEMO_MODE__", "false")
            page = page.replace("__DATA_SOURCE__", "Private usage")
            page = page.replace("__SYNC_BUTTON__", "")
            page = page.replace("__LOGOUT_BUTTON__", '<button class="button" id="logout">Log out</button>')
            page = page.replace("fetch('/api/dashboard'", "fetch('/api/me/dashboard'")
            page = page.replace("Set a local token budget to track this month’s usage.", "Set a monthly token budget below to track this month’s usage.")
            page = page.replace(
                "No usage recorded yet. Use <strong>Sync Codex usage</strong> to import local usage.",
                "No private usage records yet.",
            )
            page = page.replace(
                "No usage recorded yet. Sync Codex usage to read your local session usage.",
                "No private usage records yet.",
            )
            tools_markup = """<section class="card section" aria-label="Account usage tools"><div class="section-head"><div><h2>Import usage bundle</h2><div class="hint">Upload a JSON bundle exported by Agent Budget Guard. Only token metadata is imported.</div></div></div><input id="usage-file" type="file" accept="application/json,.json"><button class="button primary" id="import-usage" type="button">Import usage</button><div class="hint" id="import-result" aria-live="polite"></div><div style="height:1px;background:var(--line);margin:16px 0"></div><h2>Connect local Codex CLI</h2><div class="hint">Create a one-time sync token, then run <code>python -m agent_budget_guard.cli cloud-sync --url https://YOUR-DOMAIN --token YOUR_TOKEN</code> on your machine. Store the token securely.</div><button class="button" id="make-sync-token" type="button">Generate sync token</button><input id="sync-token" readonly placeholder="Token appears once here" style="width:100%;margin-top:8px"><div class="hint" id="sync-result" aria-live="polite"></div><div style="height:1px;background:var(--line);margin:16px 0"></div><h2>Monthly budget</h2><div class="hint">Set a token limit for the current UTC month.</div><div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:12px"><input id="monthly-budget" type="number" min="1" max="1000000000000000" step="1" placeholder="Monthly token limit" style="max-width:260px"><button class="button" id="save-budget" type="button">Save budget</button></div><div class="hint" id="budget-result" aria-live="polite"></div></section>"""
            page = page.replace('<div class="statusline" id="updated" aria-live="polite">Loading usage…</div>', '<div class="statusline" id="updated" aria-live="polite">Loading usage…</div>' + tools_markup)
            page = page.replace(" · local ledger", " · private account")
            page = page.replace("refresh.addEventListener('click',load);", "refresh.addEventListener('click',load);"
                "const csrfToken=()=>{const c=document.cookie.split('; ').find(x=>x.startsWith('abg_csrf='));return c?decodeURIComponent(c.slice('abg_csrf='.length)):''};"
                "document.getElementById('make-sync-token').addEventListener('click',async()=>{const o=document.getElementById('sync-result');try{const r=await fetch('/api/me/sync-token',{method:'POST',headers:{'X-CSRF-Token':csrfToken()}});const d=await r.json();if(!r.ok||!d.ok)throw Error(d.message||'Could not create token');document.getElementById('sync-token').value=d.token;o.textContent='Token generated. Copy it now; it will not be shown again.'}catch(e){o.textContent=e.message}});"
                "document.getElementById('import-usage').addEventListener('click',async()=>{const f=document.getElementById('usage-file').files[0],o=document.getElementById('import-result');if(!f){o.textContent='Choose a JSON bundle first.';return}try{const raw=await f.text();JSON.parse(raw);const r=await fetch('/api/me/usage/import',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken()},body:raw});const d=await r.json();if(!r.ok||!d.ok)throw Error(d.message||'Import failed.');o.textContent=`Imported ${d.imported}; skipped duplicates ${d.skipped}.`;await load()}catch(e){o.textContent=e.message}});"
                "document.getElementById('save-budget').addEventListener('click',async()=>{const v=Number(document.getElementById('monthly-budget').value),o=document.getElementById('budget-result');if(!Number.isSafeInteger(v)||v<1){o.textContent='Enter a valid positive whole-number token limit.';return}try{const r=await fetch('/api/me/budget',{method:'PUT',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken()},body:JSON.stringify({monthly_tokens:v})});const d=await r.json();if(!r.ok||!d.ok)throw Error(d.message||'Could not save budget.');o.textContent='Monthly budget saved.';await load()}catch(e){o.textContent=e.message}});"
                "document.getElementById('logout').addEventListener('click',async()=>{const c=document.cookie.split('; ').find(x=>x.startsWith('abg_csrf='));"
                "const t=c?decodeURIComponent(c.slice('abg_csrf='.length)):'';const r=await fetch('/auth/logout',{method:'POST',headers:{'X-CSRF-Token':t}});"
                "if(r.ok)location.href='/';else updated.textContent='Could not log out. Refresh and try again.'});")
            return HTMLResponse(page, headers={"Cache-Control": "no-store"})

        @app.get("/api/me/dashboard")
        def private_dashboard_data(request: Request) -> JSONResponse:
            user = authenticated_user(request, hosted_database)
            if not user:
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            data = load_user_usage_summary(hosted_database, user["id"])
            return JSONResponse(data, headers={"Cache-Control": "no-store"})

        @app.post("/api/me/usage/import")
        async def import_usage(request: Request) -> JSONResponse:
            user = authenticated_user(request, hosted_database)
            if not user:
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            if not csrf_valid(request, user["csrf_token_hash"], require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                     "message": "Usage bundle was rejected."}, status_code=415)
            content_length = request.headers.get("content-length")
            if content_length is not None:
                if not content_length.isdigit():
                    return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                         "message": "Usage bundle was rejected."}, status_code=400)
                if int(content_length) > MAX_BUNDLE_BYTES:
                    return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                         "message": "Usage bundle was rejected."}, status_code=413)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BUNDLE_BYTES:
                    return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                         "message": "Usage bundle was rejected."}, status_code=413)
            try:
                result = import_user_usage_bundle(hosted_database, user["id"], bytes(body))
            except BundleValidationError as error:
                return JSONResponse({"imported": 0, "skipped": 0, "rejected": error.rejected_count,
                                     "message": "Usage bundle was rejected."}, status_code=error.status_code)
            except ValueError:
                return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                     "message": "Usage bundle could not be imported."}, status_code=400)
            except sqlite3.Error:
                return JSONResponse({"imported": 0, "skipped": 0, "rejected": 1,
                                     "message": "Usage bundle could not be imported."}, status_code=500)
            return JSONResponse({"ok": True, **result}, headers={"Cache-Control": "no-store"})

        @app.put("/api/me/budget")
        async def update_hosted_budget(request: Request) -> JSONResponse:
            user = authenticated_user(request, hosted_database)
            if not user:
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            if not csrf_valid(request, user["csrf_token_hash"], require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            try:
                payload = await request.json()
                if not isinstance(payload, dict) or set(payload) != {"monthly_tokens"}:
                    raise ValueError("Invalid budget")
                set_user_monthly_budget(hosted_database, user["id"], payload["monthly_tokens"])
            except (ValueError, TypeError, UnicodeDecodeError):
                return JSONResponse({"message": "Enter a valid positive whole-number token budget."}, status_code=400)
            except sqlite3.Error:
                return JSONResponse({"message": "Budget could not be saved."}, status_code=500)
            return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

        @app.post("/api/cloud-sync")
        async def cloud_sync(request: Request) -> JSONResponse:
            auth = request.headers.get("authorization", "")
            if not auth.startswith("Bearer "):
                return JSONResponse({"message": "A valid sync token is required."}, status_code=401)
            digest = token_hash(auth[7:].strip())
            with connect_hosted_db(hosted_database) as conn:
                account = conn.execute("SELECT user_id FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL", (digest,)).fetchone()
            if not account:
                return JSONResponse({"message": "A valid sync token is required."}, status_code=401)
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return JSONResponse({"message": "Send a JSON usage bundle."}, status_code=415)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BUNDLE_BYTES:
                    return JSONResponse({"message": "Usage bundle is too large."}, status_code=413)
            try:
                result = import_user_usage_bundle(hosted_database, int(account["user_id"]), bytes(body))
            except BundleValidationError as error:
                return JSONResponse({"message": "Usage bundle was rejected."}, status_code=error.status_code)
            except (ValueError, sqlite3.Error):
                return JSONResponse({"message": "Usage bundle could not be imported."}, status_code=400)
            return JSONResponse({"ok": True, **result}, headers={"Cache-Control": "no-store"})

        @app.post("/api/me/sync-token")
        def create_sync_token(request: Request) -> JSONResponse:
            user = authenticated_user(request, hosted_database)
            if not user:
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            if not csrf_valid(request, user["csrf_token_hash"], require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            raw = "abg_" + secrets.token_urlsafe(36)
            with connect_hosted_db(hosted_database) as conn:
                conn.execute("UPDATE api_tokens SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                             (utcnow().isoformat(timespec="seconds"), user["id"]))
                conn.execute("INSERT INTO api_tokens(user_id, token_hash, created_at) VALUES (?, ?, ?)",
                             (user["id"], token_hash(raw), utcnow().isoformat(timespec="seconds")))
            return JSONResponse({"ok": True, "token": raw}, headers={"Cache-Control": "no-store"})

        @app.get("/auth/csrf")
        def issue_csrf() -> JSONResponse:
            token = secrets.token_urlsafe(32)
            response = JSONResponse({"csrf_token": token})
            response.headers["Cache-Control"] = "no-store"
            response.set_cookie(CSRF_COOKIE, token, httponly=False, secure=secure_cookies,
                                samesite="lax", path="/", max_age=3600)
            return response

        @app.post("/auth/signup")
        async def signup(request: Request) -> JSONResponse:
            if not csrf_valid(request, require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            try:
                payload = await request.json()
            except (ValueError, UnicodeDecodeError):
                payload = {}
            email = normalize_email(payload.get("email") if isinstance(payload, dict) else None)
            password = payload.get("password") if isinstance(payload, dict) else None
            if not email or not isinstance(password, str) or not 12 <= len(password) <= 1024:
                return JSONResponse({"message": "Enter a valid email and a password of at least 12 characters."}, status_code=400)
            password_hash = PasswordHasher().hash(password)
            try:
                with connect_hosted_db(hosted_database) as conn:
                    cursor = conn.execute(
                        "INSERT INTO users(email, password_hash, created_at) VALUES (?, ?, ?)",
                        (email, password_hash, utcnow().isoformat(timespec="seconds")),
                    )
                    user_id = cursor.lastrowid
            except sqlite3.IntegrityError:
                return JSONResponse({"message": "Could not create account with those details."}, status_code=400)
            token, csrf, expires = create_session(hosted_database, user_id)
            response = JSONResponse({"ok": True, "email": email}, status_code=201)
            response.headers["Cache-Control"] = "no-store"
            _set_auth_cookies(response, token, csrf, expires, secure_cookies)
            return response

        @app.post("/auth/login")
        async def login(request: Request) -> JSONResponse:
            if not csrf_valid(request, require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            try:
                payload = await request.json()
            except (ValueError, UnicodeDecodeError):
                payload = {}
            raw_email = payload.get("email") if isinstance(payload, dict) else None
            email = normalize_email(raw_email) or "invalid-account"
            password = payload.get("password") if isinstance(payload, dict) else None
            password = password if isinstance(password, str) and len(password) <= 1024 else "invalid-password"
            client = request.client.host if request.client else "unknown"
            if rate_limited(hosted_database, email, client):
                return JSONResponse({"message": "Unable to sign in. Try again later."}, status_code=429)
            with connect_hosted_db(hosted_database) as conn:
                user = conn.execute("SELECT id, email, password_hash, is_active FROM users WHERE email = ?", (email,)).fetchone()
            valid = verify_password(password, user["password_hash"] if user and user["is_active"] else None)
            if not user or not user["is_active"] or not valid:
                return JSONResponse({"message": "Email or password is incorrect."}, status_code=401)
            clear_account_rate_limit(hosted_database, email, client)
            token, csrf, expires = create_session(hosted_database, user["id"])
            response = JSONResponse({"ok": True, "email": user["email"]})
            response.headers["Cache-Control"] = "no-store"
            _set_auth_cookies(response, token, csrf, expires, secure_cookies)
            return response

        @app.get("/auth/me")
        def whoami(request: Request) -> JSONResponse:
            user = current_user(request, hosted_database)
            if not user or session_is_expired(user):
                if user:
                    with connect_hosted_db(hosted_database) as conn:
                        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(request.cookies[SESSION_COOKIE]),))
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            if not csrf_valid(request, user["csrf_token_hash"], require_https=secure_cookies):
                return JSONResponse({"message": "Authentication required."}, status_code=401)
            response = JSONResponse({"id": user["id"], "email": user["email"]})
            response.headers["Cache-Control"] = "no-store"
            return response

        @app.post("/auth/logout")
        def logout(request: Request) -> JSONResponse:
            user = current_user(request, hosted_database)
            if not user or session_is_expired(user) or not csrf_valid(request, user["csrf_token_hash"], require_https=secure_cookies):
                return JSONResponse({"message": "Request could not be completed."}, status_code=403)
            with connect_hosted_db(hosted_database) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(request.cookies[SESSION_COOKIE]),))
            response = JSONResponse({"ok": True})
            response.delete_cookie(SESSION_COOKIE, path="/", secure=secure_cookies, httponly=True, samesite="lax")
            response.delete_cookie(CSRF_COOKIE, path="/", secure=secure_cookies, samesite="lax")
            return response

    return app


def _set_auth_cookies(response, token: str, csrf: str, expires: str, secure: bool) -> None:
    expires_at = datetime.fromisoformat(expires)
    response.set_cookie(SESSION_COOKIE, token, httponly=True, secure=secure, samesite="lax",
                        path="/", max_age=SESSION_HOURS * 3600, expires=expires_at)
    response.set_cookie(CSRF_COOKIE, csrf, httponly=False, secure=secure, samesite="lax",
                        path="/", max_age=SESSION_HOURS * 3600, expires=expires_at)


_LANDING_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#080d19"><title>Agent Budget Guard · Token intelligence</title>
<style>
:root{color-scheme:dark;--bg:#080d19;--panel:#101a2b;--muted:#91a1ba;--text:#edf4ff;--mint:#54e0c1;--blue:#6b9cff;--line:rgba(151,180,225,.15)}*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 78% 34%,rgba(38,104,177,.2),transparent 36%),radial-gradient(ellipse at 15% 85%,rgba(34,190,164,.1),transparent 30%),var(--bg);color:var(--text);font:15px/1.6 Inter,ui-sans-serif,system-ui,-apple-system,sans-serif;overflow-x:hidden}.top{max-width:1160px;margin:auto;padding:26px 28px;display:flex;align-items:center;justify-content:space-between}.brand{display:flex;gap:11px;align-items:center;font-weight:800;letter-spacing:-.03em}.mark{width:36px;height:36px;border-radius:11px;background:linear-gradient(145deg,#61e7c8,#347bdc);display:grid;place-items:center;color:#071321;box-shadow:0 0 28px #48d9c344}.mark svg{width:22px}.nav{display:flex;gap:22px;align-items:center}.nav a{color:#aab8cc;text-decoration:none}.nav .signin{border:1px solid var(--line);padding:9px 15px;border-radius:10px;color:#e8f1ff}.wrap{max-width:1160px;margin:auto;padding:48px 28px 80px}.hero{display:grid;grid-template-columns:1.02fr .98fr;gap:46px;align-items:center;min-height:530px}.eyebrow{display:inline-flex;gap:9px;align-items:center;border:1px solid rgba(84,224,193,.24);background:rgba(84,224,193,.07);padding:7px 12px;border-radius:999px;color:var(--mint);font-size:11px;font-weight:800;letter-spacing:.16em;text-transform:uppercase}.pulse{width:7px;height:7px;border-radius:50%;background:var(--mint);box-shadow:0 0 12px var(--mint)}h1{font-size:clamp(46px,6vw,76px);letter-spacing:-.065em;line-height:1.02;margin:23px 0 18px;max-width:650px}h1 span{background:linear-gradient(95deg,#fff 10%,#8bb8ff 55%,#5be2c2);-webkit-background-clip:text;background-clip:text;color:transparent}.lead{font-size:17px;color:var(--muted);max-width:570px;line-height:1.8}.actions{display:flex;gap:12px;flex-wrap:wrap;margin:30px 0 22px}.btn{display:inline-flex;align-items:center;gap:10px;padding:13px 19px;border-radius:12px;text-decoration:none;font-weight:750;transition:transform .2s,box-shadow .2s}.btn:hover{transform:translateY(-2px)}.primary{background:linear-gradient(110deg,#4c8df5,#4cceb9);color:#061321;box-shadow:0 10px 32px #3d9ce633}.secondary{background:#111d30;border:1px solid var(--line);color:#e8f1ff}.micro{color:#72839c;font-size:12px}.visual{position:relative;min-height:430px;display:grid;place-items:center}.glow{position:absolute;width:330px;height:330px;border-radius:50%;background:#2b8dce22;filter:blur(40px)}.orbit{position:absolute;width:390px;height:260px;border:1px solid #71a8db35;border-radius:50%;transform:rotate(-25deg)}.orbit.two{width:440px;height:300px;transform:rotate(38deg);border-color:#56dfc12b}.core{position:relative;width:min(330px,82vw);padding:24px;border:1px solid #9abce33a;border-radius:24px;background:linear-gradient(145deg,rgba(24,43,68,.96),rgba(10,19,33,.96));box-shadow:0 30px 90px #0008,0 0 60px #4c9dca1b;backdrop-filter:blur(16px);transform:rotate(-3deg);animation:float 6s ease-in-out infinite}.core-head{display:flex;justify-content:space-between;align-items:center;color:#a9bad0;font-size:12px}.live{color:var(--mint);font-size:10px;letter-spacing:.12em}.big{font-size:34px;font-weight:850;letter-spacing:-.05em;margin:17px 0 2px}.sub{color:#8396b1;font-size:11px}.bars{height:105px;display:flex;align-items:end;gap:9px;margin:20px 0 15px}.bars i{display:block;flex:1;border-radius:7px 7px 3px 3px;background:linear-gradient(180deg,#61e2c3,#4284d9);box-shadow:0 0 16px #5bd9c422;animation:grow 1.1s ease both}.bars i:nth-child(1){height:30%}.bars i:nth-child(2){height:49%}.bars i:nth-child(3){height:38%}.bars i:nth-child(4){height:68%}.bars i:nth-child(5){height:56%}.bars i:nth-child(6){height:88%}.bars i:nth-child(7){height:72%}.core-foot{display:flex;justify-content:space-between;border-top:1px solid var(--line);padding-top:13px;color:#91a4bd;font-size:11px}.float-card{position:absolute;padding:12px 15px;border:1px solid var(--line);border-radius:13px;background:#111f33eF;box-shadow:0 15px 45px #0006;backdrop-filter:blur(12px);font-size:12px}.float-card b{display:block;font-size:17px}.fc1{top:54px;right:0}.fc1 b{color:var(--mint)}.fc2{bottom:54px;left:0}.fc2 b{color:#91b9ff}@keyframes float{0%,100%{transform:translateY(0) rotate(-3deg)}50%{transform:translateY(-12px) rotate(-1deg)}}@keyframes grow{from{height:4%}to{}}.features{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:42px}.feature{padding:22px;border:1px solid var(--line);border-radius:17px;background:linear-gradient(145deg,#111d30cc,#0d1727cc)}.feature-icon{width:36px;height:36px;display:grid;place-items:center;border-radius:11px;background:#5be0c114;color:var(--mint);font-size:18px}.feature h2{font-size:16px;margin:13px 0 4px}.feature p{font-size:13px;color:var(--muted);margin:0}.foot{margin-top:36px;text-align:center;color:#667992;font-size:11px}@media(max-width:760px){.top{padding:20px}.nav a:not(.signin){display:none}.wrap{padding:28px 20px 55px}.hero{grid-template-columns:1fr;gap:8px;min-height:0}.visual{min-height:370px;order:2}.features{grid-template-columns:1fr}h1{font-size:51px}.lead{font-size:15px}.fc1{right:2px}.fc2{left:0}}
</style></head><body>
<header class="top"><div class="brand"><span class="mark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.8 20 7v10l-8 4.2L4 17V7z"/><path d="m8 12 2.5 2.5L16.5 8"/></svg></span>Agent Budget Guard</div><nav class="nav"><a href="#features">Features</a><a href="/login" class="signin">Sign in</a></nav></header>
<main class="wrap"><section class="hero"><div><div class="eyebrow"><span class="pulse"></span> Codex usage · budgets · visibility</div><h1>Make every token <span>count.</span></h1><p class="lead">See where your AI coding tokens go. Track usage, understand daily trends, and stay ahead of your monthly budget — with a private dashboard built for your workflow.</p><div class="actions"><a class="btn primary" href="/signup">Create account <span aria-hidden="true">↗</span></a><a class="btn secondary" href="/login">Sign in <span aria-hidden="true">→</span></a></div><div class="micro">Private by account · Token-only usage data · Built for Codex CLI</div></div>
<div class="visual" aria-label="Illustrative token usage analytics graphic"><div class="glow"></div><div class="orbit"></div><div class="orbit two"></div><div class="core"><div class="core-head"><span>USAGE OVERVIEW</span><span class="live">● LIVE PREVIEW</span></div><div class="big">49,900 <span style="font-size:13px;color:#7e91ac;font-weight:600">tokens</span></div><div class="sub">Illustrative monthly usage</div><div class="bars"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div><div class="core-foot"><span>INPUT + CACHED</span><span>OUTPUT</span><span>MONTHLY BUDGET</span></div></div><div class="float-card fc1"><span>Budget status</span><b>49.9% used</b><span style="color:#8194ad">50,100 remaining</span></div><div class="float-card fc2"><span>Daily insights</span><b>↗ Usage trends</b><span style="color:#8194ad">Understand your activity</span></div></div></section>
<section class="features" id="features"><article class="feature"><div class="feature-icon">◈</div><h2>Usage visibility</h2><p>Understand input, cached and output token usage in one place.</p></article><article class="feature"><div class="feature-icon">◎</div><h2>Budget awareness</h2><p>Set a monthly token limit with 80% warnings and exceeded status.</p></article><article class="feature"><div class="feature-icon">⌁</div><h2>Private by design</h2><p>Your hosted account keeps usage records separated from other users.</p></article></section><div class="foot">Agent Budget Guard · Token visibility for your AI workflow</div></main></body></html>"""

_AUTH_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>__MODE__ · Agent Budget Guard</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#08111f;color:#e8f0fb;font:15px system-ui}.panel{width:min(420px,calc(100% - 36px));padding:30px;border:1px solid #22344d;border-radius:18px;background:#101d30}h1{margin:0 0 6px}p,.hint{color:#91a5be;font-size:13px}label{display:block;margin:16px 0 6px}input{width:100%;box-sizing:border-box;padding:12px;border-radius:9px;border:1px solid #315071;background:#091625;color:white}button{width:100%;margin-top:20px;padding:12px;border:0;border-radius:9px;background:#286cc4;color:white;font-weight:700;cursor:pointer}.link{color:#55d8c1}.error{color:#ff929a;min-height:20px}a{color:#55d8c1}</style></head><body><main class="panel"><h1 id="heading">__MODE__</h1><p>Agent Budget Guard account</p><form id="auth"><label>Email</label><input id="email" type="email" autocomplete="email" required maxlength="254"><label>Password</label><input id="password" type="password" autocomplete="__AUTOCOMPLETE__" required minlength="12" maxlength="1024"><div class="hint" id="password-hint">At least 12 characters.</div><button id="submit" type="submit">__MODE__</button><div class="error" id="error" role="alert"></div></form><p id="switch"></p><p><a href="/">← Home</a></p></main><script>const mode='__MODE__',heading=document.getElementById('heading'),submit=document.getElementById('submit');const signup=mode==='signup';heading.textContent=signup?'Create your account':'Welcome back';submit.textContent=signup?'Create account':'Sign in';document.getElementById('password').autocomplete=signup?'new-password':'current-password';document.getElementById('password-hint').style.display=signup?'block':'none';document.getElementById('switch').innerHTML=signup?'Already registered? <a href="/login">Sign in</a>':'New here? <a href="/signup">Create an account</a>';async function csrf(){const r=await fetch('/auth/csrf');if(!r.ok)throw Error('Could not start secure session.');return (await r.json()).csrf_token}document.getElementById('auth').addEventListener('submit',async e=>{e.preventDefault();const error=document.getElementById('error');submit.disabled=true;error.textContent='';try{const token=await csrf();const r=await fetch('/auth/'+(signup?'signup':'login'),{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':token},body:JSON.stringify({email:document.getElementById('email').value,password:document.getElementById('password').value})});const d=await r.json();if(!r.ok)throw Error(d.message||'Authentication failed.');location.href='/dashboard'}catch(err){error.textContent=err.message}finally{submit.disabled=false}});</script></body></html>""".replace("__AUTOCOMPLETE__", "new-password")


_PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark"><title>Agent Budget Guard</title><style>
:root{color-scheme:dark;--bg:#08111f;--panel:#101d30;--panel2:#13243a;--line:#22344d;--text:#e8f0fb;--muted:#8fa3bd;--blue:#5b9cff;--teal:#42d6bd;--yellow:#f5bd54;--red:#ff737f}
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 12% -10%,#16345a 0,transparent 38%),var(--bg);color:var(--text);font:15px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
.shell{max-width:1160px;margin:auto;padding:38px 28px 56px}.top{display:flex;align-items:center;justify-content:space-between;gap:20px;margin-bottom:28px}.brand{display:flex;align-items:center;gap:15px}.mark{width:48px;height:48px;border-radius:15px;display:grid;place-items:center;background:linear-gradient(145deg,#2870d5,#23b9b1);box-shadow:0 8px 30px #1673bd44;font-size:21px;font-weight:800}.eyebrow,.hint,.sub{color:var(--muted)}.eyebrow{text-transform:uppercase;letter-spacing:.13em;font-weight:700;font-size:11px}.title{font-size:clamp(24px,4vw,32px);letter-spacing:-.04em;margin:1px 0 0}.actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.local{display:flex;align-items:center;gap:8px;border:1px solid var(--line);border-radius:999px;padding:8px 12px;color:#b9c9dc;font-size:13px}.dot{width:7px;height:7px;border-radius:50%;background:var(--teal);box-shadow:0 0 12px #42d6bd99}.button{border:1px solid #315071;background:#142944;color:var(--text);padding:10px 14px;border-radius:11px;font:600 13px inherit;cursor:pointer;transition:transform .18s,border-color .18s,background .18s}.button:hover{transform:translateY(-1px);border-color:#5b9cff;background:#193454}.button.primary{background:#2665ba;border-color:#347cdd}.button:disabled{opacity:.55;cursor:wait;transform:none}.statusline{min-height:26px;color:var(--muted);font-size:12px;margin:-14px 0 18px;text-align:right}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.card{background:linear-gradient(155deg,#122138,#0e1a2b);border:1px solid var(--line);border-radius:17px;padding:21px;box-shadow:0 12px 32px #0002;transition:transform .2s,border-color .2s}.card:hover{transform:translateY(-2px);border-color:#365477}.metric-card{min-height:144px;position:relative;overflow:hidden}.metric-card:after{content:"";position:absolute;width:100px;height:100px;border-radius:50%;right:-42px;top:-48px;background:var(--glow);filter:blur(3px);opacity:.15}.label{color:#a9bad0;font-size:13px;font-weight:600}.metric{font-size:clamp(27px,4vw,36px);font-weight:750;letter-spacing:-.045em;margin-top:12px;font-variant-numeric:tabular-nums}.metric-note{color:var(--muted);font-size:12px;margin-top:3px}.accent-blue{--glow:var(--blue)}.accent-teal{--glow:var(--teal)}.accent-violet{--glow:#9b8cff}
.section{margin-top:18px}.section-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:19px}.section h2{font-size:16px;margin:0 0 3px;letter-spacing:-.01em}.hint{font-size:12px}.budget-top{display:flex;justify-content:space-between;gap:16px;align-items:flex-end;margin:15px 0 12px}.budget-main{font-size:22px;font-weight:720;font-variant-numeric:tabular-nums}.budget-pct{font-size:14px;font-weight:700}.track{height:11px;background:#091321;border:1px solid #263950;border-radius:20px;overflow:hidden}.fill{height:100%;width:0;border-radius:inherit;background:linear-gradient(90deg,#388cf3,#48d1bc);transition:width .55s ease}.budget.warning .fill{background:linear-gradient(90deg,#f5bd54,#f49d4a)}.budget.exceeded .fill{background:linear-gradient(90deg,#ff737f,#e9516b)}.budget.warning .budget-pct{color:var(--yellow)}.budget.exceeded .budget-pct{color:var(--red)}.budget-foot{display:flex;justify-content:space-between;margin-top:10px;color:var(--muted);font-size:12px}.badge{border-radius:999px;padding:5px 9px;font-size:11px;font-weight:700;background:#12372f;color:var(--teal)}.warning .badge{background:#403119;color:var(--yellow)}.exceeded .badge{background:#421e2b;color:var(--red)}
.chart{padding-bottom:18px}.legend{display:flex;gap:16px;color:#b3c2d5;font-size:12px}.legend span{display:flex;align-items:center;gap:7px}.swatch{width:8px;height:8px;border-radius:50%;background:var(--blue)}.swatch.out{background:var(--teal)}.days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:10px;margin-top:20px}.day{min-width:0;background:#0a1626;border:1px solid #1c3047;border-radius:12px;padding:12px 10px;transition:border-color .18s}.day:hover{border-color:#426488}.day-date{font-size:11px;color:#aabbd0;font-weight:650;white-space:nowrap}.bars{height:132px;display:flex;align-items:flex-end;justify-content:center;gap:7px;padding:12px 0 9px;border-bottom:1px solid #25374e}.bar{width:min(22px,34%);height:var(--h);min-height:0;border-radius:5px 5px 2px 2px;transition:height .45s ease,filter .18s}.bar:hover{filter:brightness(1.35)}.bar.input{background:linear-gradient(180deg,#68acff,#3579d6)}.bar.output{background:linear-gradient(180deg,#5ee2ca,#1d9c91)}.day-values{display:grid;gap:3px;margin-top:8px;font-size:10px;color:#91a5be;font-variant-numeric:tabular-nums}.day-values b{color:#d9e5f4;font-weight:650}.empty{grid-column:1/-1;padding:32px 12px;text-align:center;color:var(--muted);border:1px dashed #2a405b;border-radius:12px}.notice{padding:14px 16px;border-radius:12px;background:#17253a;color:#bdcbe0;border:1px solid var(--line)}.notice strong{color:var(--text)}.error{color:#ff929a}
@media(max-width:760px){.shell{padding:27px 18px 40px}.top{align-items:flex-start}.grid{gap:11px}.card{padding:18px}.days{gap:7px}.day{padding:10px 6px}.bars{height:116px;gap:5px}}
@media(max-width:560px){.shell{padding:20px 14px 32px}.top{display:block}.brand{margin-bottom:16px}.actions{justify-content:flex-start}.statusline{text-align:left;margin:6px 0 12px}.grid{grid-template-columns:1fr 1fr}.metric-card{min-height:126px;padding:15px}.metric-card:last-child{grid-column:1/-1;min-height:110px}.metric{font-size:27px;margin-top:8px}.section{margin-top:13px}.budget-top{align-items:flex-start;flex-direction:column;gap:4px}.days{grid-template-columns:repeat(7,minmax(67px,1fr));overflow-x:auto;padding-bottom:5px}.day-date{font-size:10px}.bars{height:98px}.chart{overflow:hidden}.legend{font-size:11px}.budget-foot{gap:10px}.budget-foot span:last-child{text-align:right}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{scroll-behavior:auto!important;transition:none!important}}
</style></head><body><main class="shell">
<header class="top"><div class="brand"><div class="mark" aria-hidden="true">A</div><div><div class="eyebrow">Usage dashboard</div><h1 class="title">Agent Budget Guard</h1></div></div><div class="actions"><span class="local"><i class="dot"></i><span id="source">__DATA_SOURCE__</span></span><button class="button" id="refresh">↻ &nbsp;Refresh</button>__SYNC_BUTTON____LOGOUT_BUTTON__</div></header>
<div class="statusline" id="updated" aria-live="polite">Loading usage…</div><div id="app" aria-live="polite"></div>
</main><script>
const isDemo=__DEMO_MODE__, app=document.getElementById('app'), updated=document.getElementById('updated'), refresh=document.getElementById('refresh'), sync=document.getElementById('sync');
const fmt=n=>Number(n||0).toLocaleString();
function render(d){const t=d.tokens||{}, b=d.budget;let out=isDemo?`<div class="notice section"><strong>DEMO:</strong> Synthetic sample usage · not real account data</div>`:'';out+=`<div class="grid"><section class="card metric-card accent-blue"><div class="label">Input tokens</div><div class="metric">${fmt(t.input)}</div><div class="metric-note">Across ${fmt(d.records)} recorded events</div></section><section class="card metric-card accent-teal"><div class="label">Cached input tokens</div><div class="metric">${fmt(t.cached_input)}</div><div class="metric-note">Included in input usage</div></section><section class="card metric-card accent-violet"><div class="label">Output tokens</div><div class="metric">${fmt(t.output)}</div><div class="metric-note">Generated by Codex</div></section></div>`;
if(b){const state=b.exceeded?'exceeded':b.warning?'warning':'normal', label=b.exceeded?'Budget exceeded':b.warning?'Approaching budget':'Within budget', width=Math.max(0,Math.min(100,b.percentage));out+=`<section class="card section budget ${state}"><div class="section-head"><div><h2>Monthly token budget</h2><div class="hint">Current UTC month · input + output tokens</div></div><span class="badge">${label}</span></div><div class="budget-top"><div class="budget-main">${fmt(b.used)} <span class="hint">/ ${fmt(b.budget)} tokens</span></div><div class="budget-pct">${Number(b.percentage).toFixed(1)}%</div></div><div class="track" role="progressbar" aria-label="Monthly token budget" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.min(100,b.percentage)}"><div class="fill" style="width:${width}%"></div></div><div class="budget-foot"><span>${fmt(b.remaining)} tokens remaining</span><span>${label}</span></div></section>`}else{out+=`<section class="card section"><div class="section-head"><div><h2>Monthly token budget</h2><div class="hint">Set a local token budget to track this month’s usage.</div></div></div></section>`}
out+=`<section class="card section chart"><div class="section-head"><div><h2>Daily usage</h2><div class="hint">Last 7 UTC dates · each series scaled independently</div></div><div class="legend"><span><i class="swatch"></i>Input</span><span><i class="swatch out"></i>Output</span></div></div>`;
if(!d.records)out+=`<div class="empty">No usage recorded yet. Use <strong>Sync Codex usage</strong> to import local usage.</div>`;else if(!d.daily_available)out+=`<div class="empty">Daily breakdown is unavailable because this ledger has no event timestamps.</div>`;else if(!d.daily?.length||!d.daily.some(x=>x.input||x.output))out+=`<div class="empty">No usage in the last 7 UTC dates.</div>`;else{const mi=Math.max(1,...d.daily.map(x=>x.input)),mo=Math.max(1,...d.daily.map(x=>x.output));out+='<div class="days">'+d.daily.map(x=>{const ih=x.input?Math.max(7,x.input/mi*100):0,oh=x.output?Math.max(7,x.output/mo*100):0;return `<div class="day"><div class="day-date">${x.date.slice(5)}</div><div class="bars" aria-label="${x.date}: ${fmt(x.input)} input, ${fmt(x.output)} output"><div class="bar input" style="--h:${ih}%" title="${fmt(x.input)} input tokens"></div><div class="bar output" style="--h:${oh}%" title="${fmt(x.output)} output tokens"></div></div><div class="day-values"><span>In <b>${fmt(x.input)}</b></span><span>Out <b>${fmt(x.output)}</b></span></div></div>`}).join('')+'</div>'}out+='</section>';if(!d.records&&!isDemo)out=`<div class="notice" style="margin-top:16px">No usage recorded yet. Sync Codex usage to read your local session usage.</div>`+out;app.innerHTML=out;updated.textContent='Last refreshed '+new Date(d.refreshed_at).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'})+(isDemo?' · demo data':' · local ledger')}
async function load(){refresh.disabled=true;try{const r=await fetch('/api/dashboard',{cache:'no-store'});if(!r.ok)throw Error('Could not refresh dashboard data.');render(await r.json())}catch(e){updated.innerHTML='<span class="error">'+e.message+'</span>'}finally{refresh.disabled=false}}
refresh.addEventListener('click',load);if(sync)sync.addEventListener('click',async()=>{sync.disabled=true;sync.textContent='Syncing…';updated.textContent='Reading local Codex sessions…';try{const r=await fetch('/api/sync',{method:'POST'}),data=await r.json();if(!r.ok||!data.ok)throw Error(data.message||'Codex usage sync failed.');render(data.dashboard);updated.textContent=`Sync complete · ${fmt(data.imported)} new record${data.imported===1?'':'s'} · last refreshed `+new Date(data.dashboard.refreshed_at).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'})}catch(e){updated.innerHTML='<span class="error">'+e.message+'</span>'}finally{sync.disabled=false;sync.textContent='Sync Codex usage'}});load();
</script></body></html>'''
