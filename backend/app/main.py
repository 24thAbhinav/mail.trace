"""FastAPI application entry point (minimal: DB init + Gmail OAuth)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlmodel import Session, select

from app.api.applications import router as applications_router
from app.db import database
from app.db.database import create_db_and_tables, get_session
from app.db.models import Email, EmailStatus, GmailToken
from app.gmail.oauth import (
    CODE_VERIFIER_COOKIE,
    STATE_COOKIE,
    STATE_MAX_AGE,
    GmailAuthError,
    GmailAuthSettings,
    authorization_url,
    exchange_code,
    generate_state,
)
from app.gmail.service import build_service, register_watch, renew_watch_if_configured
from app.gmail.sync import (
    GmailSyncError,
    HistoryExpiredError,
    full_sync,
    sync_history,
)
from app.services.email_processor import process_pending_emails


# Gmail watches expire after ~7 days; renew comfortably before then.
WATCH_RENEW_INTERVAL_SECONDS = 6 * 24 * 60 * 60


async def _renew_watch_periodically() -> None:
    """Re-register the Gmail watch every ~6 days while the app is running."""
    while True:
        await asyncio.sleep(WATCH_RENEW_INTERVAL_SECONDS)
        await asyncio.to_thread(renew_watch_if_configured)


@asynccontextmanager
async def lifespan(app: FastAPI):
    create_db_and_tables()

    # Gmail watches expire after ~7 days. Renew on startup (Render wakes from
    # sleep by re-running startup) and periodically while the app stays up, so
    # push notifications never silently stop.
    await asyncio.to_thread(renew_watch_if_configured)
    renewal_task = asyncio.create_task(_renew_watch_periodically())

    try:
        yield
    finally:
        renewal_task.cancel()
        try:
            await renewal_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Job Tracker", lifespan=lifespan)

# ── CORS ────────────────────────────────────────────────────────────────────
# In production, set ALLOWED_ORIGINS to your Vercel frontend URL(s), e.g.:
#   ALLOWED_ORIGINS=https://mail-trace.vercel.app,https://mailtrace.your-domain.com
_raw_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:3000")
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(applications_router)


def get_settings() -> GmailAuthSettings:
    try:
        return GmailAuthSettings.from_env()
    except GmailAuthError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def get_gmail_service(
    settings: GmailAuthSettings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    """FastAPI dependency that yields an authenticated Gmail API client."""
    return build_service(settings, session=session)


logger = logging.getLogger(__name__)

# Upper bound on emails drained per background run, so one run stays bounded.
PROCESS_BATCH_LIMIT = 25


def _drain_pending_emails(limit: int = PROCESS_BATCH_LIMIT) -> None:
    """Process pending raw emails in a fresh, self-closing session.

    Scheduled as a FastAPI background task so the Pub/Sub HTTP response is not
    blocked by (potentially slow) LLM processing. The request-scoped session is
    already closed by the time this runs, so it opens and closes its own
    ``Session`` on the project's engine.
    """
    try:
        with Session(database.engine) as session:
            process_pending_emails(session, limit=limit)
    except Exception:
        logger.exception("Background email processing failed")


@app.get("/auth/google", tags=["auth"])
def google_oauth_start(
    request: Request,
    settings: GmailAuthSettings = Depends(get_settings),
):
    """Redirect to Google's OAuth consent screen."""
    state = generate_state()
    url, code_verifier = authorization_url(settings, state)
    response = RedirectResponse(url)
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=STATE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        CODE_VERIFIER_COOKIE,
        code_verifier,
        max_age=STATE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/auth/google/callback", tags=["auth"])
def google_oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    settings: GmailAuthSettings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    """Validate OAuth state, exchange the code, and store the token in DB."""
    if error:
        raise HTTPException(status_code=400, detail=f"Google OAuth error: {error}")

    if not code:
        raise HTTPException(status_code=400, detail="Missing 'code' parameter.")

    expected_state = request.cookies.get(STATE_COOKIE)
    if (
        not state
        or not expected_state
        or not secrets.compare_digest(state, expected_state)
    ):
        raise HTTPException(
            status_code=400, detail="Invalid or missing 'state' parameter."
        )

    code_verifier = request.cookies.get(CODE_VERIFIER_COOKIE)
    try:
        exchange_code(settings, code, code_verifier, session=session)
    except GmailAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    frontend_url = os.getenv("FRONTEND_URL") or "http://localhost:5173"
    response = RedirectResponse(frontend_url.rstrip("/"), status_code=303)
    response.delete_cookie(STATE_COOKIE)
    response.delete_cookie(CODE_VERIFIER_COOKIE)
    return response


@app.get("/auth/google/status", tags=["auth"])
def google_oauth_status(
    settings: GmailAuthSettings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    """Return whether Gmail is connected and the account email when available."""
    token = session.exec(
        select(GmailToken).order_by(GmailToken.updated_at.desc())
    ).first()
    if token is None:
        return {"connected": False, "email": None}

    email = token.email_address if token.email_address != "__default__" else None
    if email is None:
        try:
            profile = (
                build_service(settings, session=session)
                .users()
                .getProfile(userId="me")
                .execute()
            )
            email = profile.get("emailAddress")
        except Exception:
            logger.exception("Could not resolve the connected Gmail address")

    return {"connected": True, "email": email}


@app.get("/processing/status", tags=["processing"])
def processing_status(session: Session = Depends(get_session)):
    """Return the current email-processing activity for the dashboard."""
    processing_count = session.exec(
        select(func.count())
        .select_from(Email)
        .where(Email.status == EmailStatus.PROCESSING)
    ).one()
    pending_count = session.exec(
        select(func.count())
        .select_from(Email)
        .where(Email.status == EmailStatus.PENDING)
    ).one()
    current = session.exec(
        select(Email)
        .where(Email.status == EmailStatus.PROCESSING)
        .order_by(Email.updated_at.desc())
    ).first()

    return {
        "processing": processing_count > 0,
        "processing_count": processing_count,
        "pending_count": pending_count,
        "current": (
            {
                "subject": current.subject,
                "sender_email": current.sender_email,
            }
            if current
            else None
        ),
    }


@app.post("/gmail/watch")
def start_gmail_watch(
    settings: GmailAuthSettings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    try:
        return register_watch(settings, session)
    except GmailAuthError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/gmail/sync", tags=["gmail"])
def trigger_full_sync(
    background_tasks: BackgroundTasks,
    max_messages: int = 100,
    session: Session = Depends(get_session),
    service=Depends(get_gmail_service),
):
    """Bounded mailbox resync.

    Pulls up to ``max_messages`` of the newest messages (default 100, capped at
    500) so a manual sync never walks an entire large mailbox. Persists any
    unseen messages as ``PENDING`` and returns ``{"fetched", "processed"}`` where
    ``fetched`` is the number of messages listed and ``processed`` is the list of
    message ids newly persisted. Newly synced emails are classified by a
    background task so this request is not blocked by LLM processing.
    """
    max_messages = max(1, min(max_messages, 500))

    profile = service.users().getProfile(userId="me").execute()
    email_address = profile["emailAddress"]

    before = set(session.exec(select(Email.message_id)).all())
    try:
        listed = full_sync(
            service, session, email_address, max_messages=max_messages
        )
    except Exception:
        session.rollback()
        return JSONResponse(status_code=500, content={"detail": "Gmail sync failed"})

    background_tasks.add_task(_drain_pending_emails)

    new_ids = [message_id for message_id in listed if message_id not in before]
    return {"fetched": len(listed), "processed": new_ids}


@app.post("/pubsub/push")
async def pubsub_push(
    request: Request,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
    service=Depends(get_gmail_service),
):
    try:
        body = await request.json()
        data = body["message"]["data"]
        notification = json.loads(base64.b64decode(data).decode("utf-8"))
        email_address = notification["emailAddress"]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return JSONResponse(
            status_code=400,
            content={"detail": "Invalid Pub/Sub payload"},
        )

    try:
        # The stored cursor is the authoritative startHistoryId; the
        # notification's historyId is only a fallback for a fresh mailbox.
        sync_history(
            service,
            session,
            email_address,
            fallback_history_id=notification.get("historyId"),
        )
    except HistoryExpiredError:
        # Cursor is too old for incremental sync: recover with a full resync.
        try:
            full_sync(service, session, email_address)
        except Exception:
            session.rollback()
            return JSONResponse(
                status_code=500,
                content={"detail": "Gmail resynchronization failed"},
            )
    except GmailSyncError as exc:
        session.rollback()
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    except Exception:
        session.rollback()
        return JSONResponse(status_code=500, content={"detail": "Gmail sync failed"})

    # Sync succeeded (incremental, or full-sync recovery above). Drain the newly
    # synced emails in the background so the HTTP response is not blocked by
    # LLM processing. The task opens its own session.
    background_tasks.add_task(_drain_pending_emails)

    return {"status": "ok"}


@app.post("/emails/process", tags=["emails"])
def trigger_email_processing(
    limit: int = 10,
    retry_failed: bool = False,
    message_id: str | None = None,
    session: Session = Depends(get_session),
):
    """Trigger processing of pending (or failed) raw emails through the LangGraph pipeline."""
    return process_pending_emails(
        session,
        limit=limit,
        retry_failed=retry_failed,
        message_id=message_id,
    )
