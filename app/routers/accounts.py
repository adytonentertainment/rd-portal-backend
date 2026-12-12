"""Verax account creation + admin approval (role-based auth).

Registration is role-aware:
  - role='writer'  → created immediately, ready to use.
  - role='admin'   → requires a valid ADMIN_SIGNUP_CODE to even create the
                     account, and lands PENDING (admin_approved=False) unless the
                     email is in the ADMIN_EMAILS bootstrap allowlist. A pending
                     admin can log in but is refused by every admin route until
                     an existing admin approves them.

Admins can also add admins directly (POST /admin/accounts/admins): a new email
gets an approved admin account and a 7-day set-password link; an existing
account is granted admin access. No signup code is involved.

This is separate from the legacy `/auth/user` signup (ACRCloud/Stripe/beta) —
Verax accounts don't need that machinery.
"""

import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette import status

from app.database.session import get_session
from app.settings.settings import get_settings
from app.logger.logger import get_logger
from app.middleware.rate_limit import check_rate_limit, signup_rate_limiter
from app.emails.emails import get_email_client
from app.models.models import User
from app.routers.auth import bcrypt_context, get_user, mint_session_token, set_session_cookie
from app.routers.statements_admin import require_admin
from app.services.portal.invites import _unique_username
from app.utils.password_validator import validate_password
from app.utils.roles import is_bootstrap_admin_email, is_effective_admin

logger = get_logger("accounts")

accounts_router = APIRouter(prefix="/auth", tags=["Accounts"])
admin_accounts_router = APIRouter(prefix="/admin/accounts", tags=["Admin Accounts"])


class RegisterRequest(BaseModel):
    email: EmailStr
    username: str
    password: str
    role: str = "writer"  # 'writer' | 'admin'
    admin_code: Optional[str] = None

    @field_validator("username")
    @classmethod
    def _username(cls, v):
        if not v or len(v) < 3 or len(v) > 30:
            raise ValueError("Username must be 3–30 characters")
        return v

    @field_validator("role")
    @classmethod
    def _role(cls, v):
        if v not in ("writer", "admin"):
            raise ValueError("role must be 'writer' or 'admin'")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v):
        ok, errors = validate_password(v)
        if not ok:
            raise ValueError("; ".join(errors))
        return v


def _mint_token(user: User) -> str:
    return mint_session_token(user)


def _user_out(user: User) -> dict:
    effective_admin = is_effective_admin(user)
    return {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "role": user.role,
        "admin_approved": bool(user.admin_approved),
        # what the account can actually DO right now
        "is_admin": effective_admin,
        "pending_admin_approval": user.role == "admin" and not effective_admin,
    }


@accounts_router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_session),
):
    """Create a Verax admin or writer account."""
    # Writer accounts are invite-only unless open signup is turned on. Admin
    # signup stays available: the first admin is created here with
    # ADMIN_SIGNUP_CODE, and the code check below still applies.
    if not get_settings().allow_public_registration and body.role != "admin":
        raise HTTPException(status_code=403, detail="Registration is invite-only.")
    await check_rate_limit(request, signup_rate_limiter)

    email = body.email.lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")
    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status_code=409, detail="Username already taken")

    admin_approved = False
    if body.role == "admin":
        # Gate 1 — a valid signup code is required to create ANY admin account
        # (even a pending one). Absent/misconfigured code => refuse.
        expected = os.getenv("ADMIN_SIGNUP_CODE")
        if not expected or body.admin_code != expected:
            raise HTTPException(
                status_code=403,
                detail="A valid admin signup code is required to create an admin account.",
            )
        # Gate 2 — bootstrap emails are auto-approved; everyone else is pending
        # until an existing admin approves them.
        admin_approved = is_bootstrap_admin_email(email)

    user = User(
        email=email,
        username=body.username,
        hashed_password=bcrypt_context.hash(body.password),
        role=body.role,
        admin_approved=admin_approved,
        activated=True,
        royalty_per_stream=0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    logger.info(
        f"registered {body.role} account {user.id} ({email}); "
        f"admin_approved={admin_approved}"
    )
    # Session in the HttpOnly cookie only; the body describes the account.
    set_session_cookie(response, _mint_token(user))
    return _user_out(user)


@accounts_router.get("/me/account")
async def my_account(user: User = Depends(get_user)):
    """The caller's own account + effective role (for the frontend to route)."""
    return _user_out(user)


# --- admin approval workflow (approved admins only) --------------------------


@admin_accounts_router.get("/admins")
async def list_admins(
    pending: Optional[bool] = None,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_session),
):
    """All admin accounts, optionally filtered to those pending approval."""
    q = db.query(User).filter(User.role == "admin")
    admins = q.order_by(User.id).all()
    rows = [
        {
            "id": u.id,
            "email": u.email,
            "username": u.username,
            "admin_approved": bool(u.admin_approved),
            "effective": is_effective_admin(u),
        }
        for u in admins
    ]
    if pending is True:
        rows = [r for r in rows if not r["effective"]]
    return {"admins": rows}


class AddAdminRequest(BaseModel):
    email: EmailStr


def _send_admin_mail(send, user: User, inviter: User) -> dict:
    """Send one admin email; report what happened instead of raising.

    The account change is already committed, so a mail failure must not turn
    into a 500 — the admin needs to know the person was added but not told.
    """
    mailer = get_email_client()
    if mailer._blocked_by_allowlist(user.email):
        return {"email_sent": False, "email_error": "Email to this address is held by EMAIL_ALLOWLIST."}
    try:
        send(mailer)(user, inviter)
        return {"email_sent": True, "email_error": None}
    except Exception as exc:  # noqa: BLE001 — delivery problem, reported to the caller
        logger.error(f"admin email to {user.email} failed: {exc}")
        return {"email_sent": False, "email_error": "The email could not be sent."}


@admin_accounts_router.post("/admins", status_code=status.HTTP_201_CREATED)
async def add_admin(
    body: AddAdminRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_session),
):
    """Make someone an admin, without the signup code.

    - No account with that email: create an approved admin account and email
      a set-password link (single use, 7 days).
    - An existing account (writer, or a pending admin): grant admin access and
      tell them by email; their password is unchanged.
    """
    email = body.email.strip().lower()
    target = (
        db.query(User).filter(func.lower(User.email) == email).order_by(User.id).first()
    )
    if target is not None and is_effective_admin(target):
        raise HTTPException(status_code=409, detail=f"{target.email} is already an admin.")

    if target is None:
        target = User(
            email=email,
            username=_unique_username(db, email),
            # Nobody knows this password; the invite link replaces it.
            hashed_password=bcrypt_context.hash(secrets.token_urlsafe(32)),
            role="admin",
            admin_approved=True,
            activated=True,
            royalty_per_stream=0,
        )
        db.add(target)
        db.commit()
        db.refresh(target)
        outcome = "invited"
        delivery = _send_admin_mail(lambda m: m.send_admin_invite_email, target, admin)
    else:
        previous_role = target.role
        target.role = "admin"
        target.admin_approved = True
        db.commit()
        db.refresh(target)
        outcome = "promoted" if previous_role != "admin" else "approved"
        delivery = _send_admin_mail(lambda m: m.send_admin_granted_email, target, admin)

    logger.info(f"admin {admin.id} added admin {target.id} ({target.email}): {outcome}")
    out = {**_user_out(target), "outcome": outcome, **delivery}
    # A new admin who never got the mail can still be handed the link directly.
    if outcome == "invited" and not delivery["email_sent"]:
        out["set_password_url"] = get_email_client().admin_invite_url(target)
    return out


@admin_accounts_router.post("/admins/{user_id}/approve")
async def approve_admin(
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_session),
):
    """Approve a pending admin account. Auditable via logs."""
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target.role != "admin":
        raise HTTPException(status_code=409, detail="User is not an admin account")
    target.admin_approved = True
    db.commit()
    logger.info(f"admin {admin.id} approved admin account {target.id} ({target.email})")
    return _user_out(target)


@admin_accounts_router.post("/admins/{user_id}/revoke")
async def revoke_admin(
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_session),
):
    """Revoke an admin's approval (they keep the account, lose admin access).
    Bootstrap ADMIN_EMAILS addresses can't be revoked this way."""
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target.id == admin.id:
        raise HTTPException(status_code=409, detail="You cannot revoke your own admin access")
    if is_bootstrap_admin_email(target.email):
        raise HTTPException(
            status_code=409, detail="Bootstrap (ADMIN_EMAILS) admins cannot be revoked here"
        )
    target.admin_approved = False
    db.commit()
    logger.info(f"admin {admin.id} revoked admin access for {target.id} ({target.email})")
    return _user_out(target)
