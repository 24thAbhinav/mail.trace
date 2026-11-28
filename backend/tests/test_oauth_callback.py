import os

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/mail-trace-oauth-test.db")
os.environ.setdefault("OPENCODE_API_KEY", "test")

from starlette.requests import Request

import app.main as main


def test_google_oauth_callback_redirects_to_frontend(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://frontend.example.test")
    monkeypatch.setattr(
        main,
        "exchange_code",
        lambda settings, code, code_verifier, session: None,
    )

    request = Request(
        {
            "type": "http",
            "headers": [
                (
                    b"cookie",
                    b"oauth_state=state; oauth_code_verifier=verifier",
                )
            ],
        }
    )
    settings = main.GmailAuthSettings(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://backend.example.test/auth/google/callback",
        token_path="/tmp/token.json",
    )

    response = main.google_oauth_callback(
        request,
        code="authorization-code",
        state="state",
        error=None,
        settings=settings,
        session=object(),
    )

    assert response.status_code == 303
    assert response.headers["location"] == "https://frontend.example.test"
