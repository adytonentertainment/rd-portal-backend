"""Clients who already set up their portal must be able to get back in.

Reported at launch (Dec 2026): clients re-opened their invite email, saw "this
link is no longer valid — ask for a new link", asked the publisher, and the
publisher's re-invite was refused with "email already has access to this
writer". Meanwhile a capitalised address ("Juan@gmail.com", as phones type it)
failed both sign-in and the password-reset email. Each step was "correct" and
together they locked people out.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database.session import get_session
from app.models.models import User
from app.models.statements import BeneficiaryAccount, Catalog, PortalInvite, Publisher, Writer
from app.routers import auth as auth_mod
from app.routers.auth import auth_router, bcrypt_context
from app.routers.portal import portal_router
from app.services.portal import invites as invite_svc

PASSWORD = "Portal-Access-1!"


@pytest.fixture()
def writer_id(session):
    pub = Publisher(name="Regalias Digitales")
    session.add(pub)
    session.flush()
    w = Writer(publisher_id=pub.id, canonical_name="Juan Perez")
    session.add(w)
    session.flush()
    session.add(BeneficiaryAccount(writer_id=w.id, account_code="C00900", catalog=Catalog.YT))
    session.commit()
    return w.id


@pytest.fixture()
def client(session, monkeypatch):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_mod, "check_rate_limit", _noop)
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(portal_router)
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def _claim(session, client, writer_id, email="juan@gmail.com"):
    _inv, raw = invite_svc.create_invite(session, writer_id, email, is_admin_invite=True)
    r = client.post("/portal/accept-invite", json={"token": raw, "password": PASSWORD, "username": "juanp"})
    assert r.status_code == 200, r.text
    return raw


def test_reopening_a_used_invite_says_the_account_is_set_up(session, client, writer_id):
    raw = _claim(session, client, writer_id)
    r = client.get(f"/portal/invites/{raw}")
    assert r.status_code == 410
    assert r.json()["detail"] == {"reason": "used"}


def test_an_old_link_for_a_client_claimed_through_a_newer_one_also_says_used(session, client, writer_id):
    old_inv, old_raw = invite_svc.create_invite(session, writer_id, "juan@gmail.com", is_admin_invite=True)
    _claim(session, client, writer_id)  # a newer link (revokes the old one) is accepted
    r = client.get(f"/portal/invites/{old_raw}")
    assert r.status_code == 410 and r.json()["detail"]["reason"] == "used"


def test_an_expired_unused_link_says_expired_and_an_unknown_one_is_404(session, client, writer_id):
    inv, raw = invite_svc.create_invite(session, writer_id, "late@gmail.com", is_admin_invite=True)
    from datetime import datetime, timedelta

    inv.expires_at = datetime.now() - timedelta(days=1)
    session.commit()
    assert client.get(f"/portal/invites/{raw}").json()["detail"] == {"reason": "expired"}
    assert client.get("/portal/invites/not-a-real-token").status_code == 404


def test_reinviting_someone_who_has_access_explains_what_to_tell_them(session, client, writer_id):
    _claim(session, client, writer_id)
    with pytest.raises(ValueError) as e:
        invite_svc.create_invite(session, writer_id, "juan@gmail.com", is_admin_invite=True)
    assert "sign in with this email" in str(e.value)
    assert "Forgot password" in str(e.value)


@pytest.mark.parametrize("typed", ["juan@gmail.com", "Juan@gmail.com", " JUAN@GMAIL.COM "])
def test_sign_in_by_email_ignores_case_and_spaces(session, client, writer_id, typed):
    _claim(session, client, writer_id)
    r = client.post("/auth/token", data={"username": typed, "password": PASSWORD})
    assert r.status_code == 200, r.text


def test_sign_in_by_username_still_works_and_wrong_password_still_fails(session, client, writer_id):
    _claim(session, client, writer_id)
    assert client.post("/auth/token", data={"username": "juanp", "password": PASSWORD}).status_code == 200
    assert client.post("/auth/token", data={"username": "Juan@gmail.com", "password": "nope-nope-1"}).status_code == 401


def test_password_reset_finds_a_capitalised_address(session, client, writer_id, monkeypatch):
    _claim(session, client, writer_id)
    sent = []
    monkeypatch.setattr(auth_mod.email_client, "send_reset_password_email", lambda user: sent.append(user.email))
    r = client.post("/auth/send-reset-password-email", json={"email": "Juan@Gmail.com "})
    assert r.status_code == 200
    assert sent == ["juan@gmail.com"]


def test_password_reset_for_an_unknown_address_sends_nothing(session, client, monkeypatch):
    sent = []
    monkeypatch.setattr(auth_mod.email_client, "send_reset_password_email", lambda user: sent.append(user.email))
    assert client.post("/auth/send-reset-password-email", json={"email": "nobody@x.com"}).status_code == 200
    assert sent == []
