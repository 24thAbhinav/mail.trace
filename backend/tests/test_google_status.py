import os

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/mail-trace-google-status.db")
os.environ.setdefault("OPENCODE_API_KEY", "test")

from sqlmodel import Session, SQLModel, create_engine

import app.main as main
from app.db.models import GmailToken


def _settings() -> main.GmailAuthSettings:
    return main.GmailAuthSettings(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://backend.example.test/auth/google/callback",
        token_path="/tmp/token.json",
    )


def test_google_oauth_status_reports_disconnected_without_token():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        result = main.google_oauth_status(settings=_settings(), session=session)

    assert result == {"connected": False, "email": None}


def test_google_oauth_status_resolves_default_token_email(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    class FakeProfileRequest:
        def execute(self):
            return {"emailAddress": "me@gmail.com"}

    class FakeUsers:
        def getProfile(self, userId):
            assert userId == "me"
            return FakeProfileRequest()

    class FakeService:
        users = lambda self: FakeUsers()

    monkeypatch.setattr(main, "build_service", lambda settings, session: FakeService())

    with Session(engine) as session:
        session.add(
            GmailToken(
                email_address="__default__",
                credentials_json="{}",
            )
        )
        session.commit()

        result = main.google_oauth_status(settings=_settings(), session=session)

    assert result == {"connected": True, "email": "me@gmail.com"}
