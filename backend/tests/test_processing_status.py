import os

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/mail-trace-processing-status.db")
os.environ.setdefault("OPENCODE_API_KEY", "test")

from sqlmodel import Session, SQLModel, create_engine

import app.main as main
from app.db.models import Email, EmailStatus


def test_processing_status_reports_idle_when_no_email_is_active():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        result = main.processing_status(session=session)

    assert result == {
        "processing": False,
        "processing_count": 0,
        "pending_count": 0,
        "current": None,
    }


def test_processing_status_reports_current_email_and_pending_count():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        session.add(
            Email(
                message_id="processing-1",
                subject="Application update from XYZ",
                sender_email="jobs@xyz.com",
                status=EmailStatus.PROCESSING,
            )
        )
        session.add(
            Email(
                message_id="pending-1",
                subject="Another application",
                status=EmailStatus.PENDING,
            )
        )
        session.commit()

        result = main.processing_status(session=session)

    assert result["processing"] is True
    assert result["processing_count"] == 1
    assert result["pending_count"] == 1
    assert result["current"] == {
        "subject": "Application update from XYZ",
        "sender_email": "jobs@xyz.com",
    }
