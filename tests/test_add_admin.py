"""Admins add other admins from the dashboard, without the signup code."""

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database.session import get_session
from app.emails.emails import EMail
from app.models.models import User
from app.routers import accounts as accounts_mod
from app.routers import auth as auth_mod
from app.routers.accounts import admin_accounts_router
from app.routers.auth import auth_router, bcrypt_context
from app.utils.roles import is_effective_admin

STRONG_PW = "VeraxLocal123!"


class _Mailer(EMail):
    """Real token/URL building; records what would have been sent."""

    sent = []
    fail = False

    def _blocked_by_allowlist(self, email):
        return False

    def _render_and_send(self, user, title, message, button, button_url):
        if _Mailer.fail:
            raise RuntimeError("smtp down")
        _Mailer.sent.append({"to": user.email, "title": title, "url": button_url})


@pytest.fixture()
def client(session, monkeypatch):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(accounts_mod, "check_rate_limit", _noop)
    monkeypatch.setattr(accounts_mod, "get_email_client", _Mailer)
    monkeypatch.setenv("ADMIN_EMAILS", "")
    _Mailer.sent, _Mailer.fail = [], False
    app = FastAPI()
    app.include_router(admin_accounts_router)
    app.include_router(auth_router)
    app.dependency_overrides[get_session] = lambda: session
    holder = {"user": None}
    app.dependency_overrides[auth_mod.get_user] = lambda: holder["user"]
    app._holder = holder
    return app, TestClient(app)


def _make(session, email, role="writer", approved=False, password=None):
    u = User(email=email, username=email.split("@")[0], role=role, admin_approved=approved,
             activated=True, royalty_per_stream=0,
             hashed_password=bcrypt_context.hash(password) if password else None)
    session.add(u)
    session.commit()
    return u


def _as_admin(app, session):
    app._holder["user"] = _make(session, "kenny@rd.com", role="admin", approved=True)


def _token(url):
    return parse_qs(urlparse(url).query)["token"][0]


def _set_password(tc, token, pw=STRONG_PW):
    return tc.post("/auth/reset-password",
                   json={"token": token, "password_new": pw, "password_new_retyped": pw})


def test_admin_invites_a_new_person_who_sets_a_password(client, session):
    app, tc = client
    _as_admin(app, session)
    r = tc.post("/admin/accounts/admins", json={"email": "Daniel@RD.com "})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["outcome"] == "invited" and body["email_sent"] is True and body["is_admin"] is True
    assert "set_password_url" not in body
    new = session.query(User).filter(User.email == "daniel@rd.com").one()
    assert new.role == "admin" and new.admin_approved and is_effective_admin(new)

    [mail] = _Mailer.sent
    assert mail["to"] == "daniel@rd.com" and "/resetPassword?token=" in mail["url"]
    assert _set_password(tc, _token(mail["url"])).status_code == 200
    session.refresh(new)
    assert bcrypt_context.verify(STRONG_PW, new.hashed_password)
    # Single use: the same link does not work twice.
    assert _set_password(tc, _token(mail["url"])).status_code == 400


def test_invite_link_lasts_days_but_a_normal_reset_still_lasts_an_hour(client, session, monkeypatch):
    app, tc = client
    _as_admin(app, session)
    tc.post("/admin/accounts/admins", json={"email": "late@rd.com"})
    invite_token = _token(_Mailer.sent[0]["url"])
    writer = _make(session, "writer@x.com", password="Whatever123!")
    reset_token = auth_mod.auth_s.dumps({"e": writer.email, "p": auth_mod.password_stamp(writer.hashed_password)})

    real = datetime

    class _Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(hours=3)

    monkeypatch.setattr(auth_mod, "datetime", _Later)
    assert _set_password(tc, reset_token).json()["detail"] == "This reset link has expired."
    assert _set_password(tc, invite_token).status_code == 200


def test_existing_writer_account_is_promoted_and_keeps_its_password(client, session):
    app, tc = client
    _as_admin(app, session)
    writer = _make(session, "josh@rd.com", password="Original123!")
    r = tc.post("/admin/accounts/admins", json={"email": "josh@rd.com"})
    assert r.status_code == 201, r.text
    assert r.json()["outcome"] == "promoted" and r.json()["email_sent"] is True
    session.refresh(writer)
    assert is_effective_admin(writer) and bcrypt_context.verify("Original123!", writer.hashed_password)
    assert _Mailer.sent[0]["title"] == "You now have admin access"


def test_pending_admin_is_approved(client, session):
    app, tc = client
    _as_admin(app, session)
    pending = _make(session, "pending@rd.com", role="admin", approved=False)
    r = tc.post("/admin/accounts/admins", json={"email": "pending@rd.com"})
    assert r.status_code == 201 and r.json()["outcome"] == "approved"
    session.refresh(pending)
    assert is_effective_admin(pending)


def test_already_admin_is_a_conflict(client, session):
    app, tc = client
    _as_admin(app, session)
    assert tc.post("/admin/accounts/admins", json={"email": "KENNY@rd.com"}).status_code == 409
    assert _Mailer.sent == []


def test_failed_email_still_adds_the_admin_and_returns_the_link(client, session):
    app, tc = client
    _as_admin(app, session)
    _Mailer.fail = True
    r = tc.post("/admin/accounts/admins", json={"email": "nomail@rd.com"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email_sent"] is False and body["email_error"]
    assert _set_password(tc, _token(body["set_password_url"])).status_code == 200


def test_only_effective_admins_can_add_admins(client, session):
    app, tc = client
    for caller in (_make(session, "w@x.com"), _make(session, "p@x.com", role="admin", approved=False)):
        app._holder["user"] = caller
        assert tc.post("/admin/accounts/admins", json={"email": "sneaky@x.com"}).status_code == 403
    assert session.query(User).filter(User.email == "sneaky@x.com").first() is None


def test_bad_email_is_rejected(client, session):
    app, tc = client
    _as_admin(app, session)
    assert tc.post("/admin/accounts/admins", json={"email": "not-an-email"}).status_code == 422
