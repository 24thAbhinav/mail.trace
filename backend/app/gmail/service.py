import logging
import os

from googleapiclient.discovery import build
from sqlmodel import Session

from app.gmail.oauth import GmailAuthSettings, get_credentials
from app.gmail.sync import ensure_cursor

logger = logging.getLogger(__name__)


def build_service(settings: GmailAuthSettings, session: Session | None = None):
    """Build an authenticated Gmail API client."""
    credentials = get_credentials(settings, session=session)
    return build("gmail", "v1", credentials=credentials)


def register_watch(settings: GmailAuthSettings, session: Session) -> dict:
    """Register (or renew) the Gmail push watch and persist the initial cursor.

    The initial ``historyId`` is stored only when no cursor exists for the
    mailbox yet; renewals never overwrite an existing cursor.
    """
    service = build_service(settings, session=session)

    watch_resp = (
        service.users()
        .watch(userId="me", body={"topicName": os.environ["GMAIL_PUBSUB_TOPIC"]})
        .execute()
    )

    profile = service.users().getProfile(userId="me").execute()
    email_address = profile["emailAddress"]

    ensure_cursor(session, email_address, str(watch_resp["historyId"]))
    session.commit()

    return watch_resp


def renew_watch_if_configured() -> dict | None:
    """Best-effort re-registration of the Gmail push watch.

    Gmail watches expire after ~7 days. Called on startup and from a periodic
    background loop so push notifications never silently stop. Returns the
    watch response, or ``None`` if renewal was skipped (no token / not
    configured) or failed. Never raises, so it is safe to call during startup.
    """
    if not os.getenv("GMAIL_PUBSUB_TOPIC"):
        return None

    try:
        settings = GmailAuthSettings.from_env()
    except Exception:
        return None

    # Imported here to avoid a circular import at module load time.
    from app.db.database import engine

    try:
        with Session(engine) as session:
            return register_watch(settings, session)
    except Exception:
        logger.exception(
            "Gmail watch renewal failed; will retry on next startup/loop tick"
        )
        return None
