"""Portal access invites (infra PRD §7.2, Dropbox-style sharing).

An invite grants ONE email access to ONE writer. Tokens are single-use and
stored only as a sha256 hash. Accepting an invite finds-or-creates the
Contact and the login User, links them to the writer, and returns both so the
caller can mint a session.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.models import User
from app.utils.password_stamp import password_stamp
from app.models.statements import (
    Contact,
    ContactRole,
    PortalInvite,
    Writer,
    WriterContact,
)

INVITE_TTL_DAYS = 14


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _unique_username(db: Session, seed: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", (seed or "").lower().split("@")[0]).strip("_") or "writer"
    candidate = base
    n = 1
    while db.query(User).filter(User.username == candidate).first() is not None:
        n += 1
        candidate = f"{base}_{n}"
    return candidate


def suggested_username(db: Session, writer_name: str) -> str:
    """What the claim form offers, before the person edits it.

    Seeded from the CLIENT's name rather than the mailbox, because the username
    is what distinguishes one portal from another when the same manager holds
    several — "amenazzy" and "canserbero" tell them apart at the login screen;
    two variations on their own address do not.
    """
    return _unique_username(db, writer_name)


class UsernameTaken(Exception):
    """The chosen username belongs to somebody already."""


def writer_ids_for_user(db: Session, user: User) -> List[int]:
    """Every client THIS LOGIN has claimed.

    One address, one login, and it holds each client whose invite it accepted —
    a client entry and a commission-partner entry, or several catalogs. The
    portal shows one at a time and lets them switch.

    Read off `writer_contact.user_id`, never off the address, because being
    LISTED on a client (an admin recording a contact email) is not the same as
    having been admitted to it.
    """
    claimed = [
        wc.writer_id
        for wc in db.query(WriterContact).filter(WriterContact.user_id == user.id)
    ]
    if not claimed:
        return []
    # An acquired catalog is never the writer's to read, whatever the links say.
    # Enforced on the READ as well as on the invite: a claim made before the
    # entry was marked, or by a route added later, must not become a leak.
    return sorted(
        w.id
        for w in db.query(Writer).filter(
            Writer.id.in_(claimed),
            Writer.publisher_owned.is_(False),
            Writer.is_house_account.is_(False),
        )
    )


def writer_ids_for_contact(db: Session, contact: Contact) -> List[int]:
    """Clients reachable by the signed-in claim.

    The portal resolves this from the login (see `current_contact`, which
    stashes the answer on the instance it returns). The fallback below is for
    callers holding only an address — an admin screen, a test — where "which
    login" is not a question that has been asked yet; it reports the clients
    that address has actually claimed, never the ones it is merely listed on.
    """
    stashed = getattr(contact, "_claim_writer_ids", None)
    if stashed is not None:
        return stashed
    return sorted(
        wc.writer_id
        for wc in db.query(WriterContact).filter(
            WriterContact.contact_id == contact.id,
            WriterContact.user_id.isnot(None),
        )
    )


def contact_for_user(db: Session, user: User) -> Optional[Contact]:
    """The address book entry behind this login.

    Looked up through the claim: one mailbox now backs several logins, so
    `Contact.user_id` can only ever name one of them and is no longer the
    authority on who is signed in.
    """
    link = (
        db.query(WriterContact).filter(WriterContact.user_id == user.id).first()
    )
    if link is not None:
        return db.get(Contact, link.contact_id)
    # Legacy claim made before identity moved onto the link.
    return db.query(Contact).filter(Contact.user_id == user.id).first()


def create_invite(
    db: Session,
    writer_id: int,
    email: str,
    role: ContactRole = ContactRole.MANAGER,
    invited_by_user_id: Optional[int] = None,
    is_admin_invite: bool = False,
) -> Tuple[PortalInvite, str]:
    """Create a pending invite; returns (invite, raw_token). The raw token is
    shown once (embedded in the link) and never stored. Any prior active
    invite for the same (writer, email) is revoked so only one link works."""
    email = email.strip().lower()
    now = datetime.now()

    writer = db.get(Writer, writer_id)
    if writer is None:
        raise ValueError("writer not found")
    # The publisher's own books are not somebody's portal. Bulk invite already
    # skipped these; the single-invite dialog did not, so one mis-click handed a
    # writer a catalog that is not theirs. Enforced here so every caller is
    # covered, not just the one that remembered.
    if writer.is_house_account or writer.publisher_owned:
        raise ValueError(
            "This catalog belongs to the publisher, not to a writer. "
            "It has no portal and cannot be invited to."
        )

    # Has THIS client's portal already been claimed by this address? Read off
    # the link, not the contact: `Contact.user_id` names whichever client this
    # address claimed first, so judging by it refused to invite a manager to
    # their second client just because they had claimed their first.
    restores: Optional[User] = None
    existing_contact = db.query(Contact).filter(Contact.email == email).first()
    if existing_contact is not None:
        already = (
            db.query(WriterContact)
            .filter(
                WriterContact.writer_id == writer_id,
                WriterContact.contact_id == existing_contact.id,
                WriterContact.user_id.isnot(None),
            )
            .first()
        )
        if already is not None:
            # The publisher re-inviting a client who already has a login is how
            # they help someone who can't get back in (launch, Dec 2026: the
            # refusal left the publisher no way to help). The link goes only to
            # the login's own address, so letting it set a new password is the
            # same trust as "Forgot password". A client sharing their portal
            # does not get this: that path must never reach somebody else's
            # login.
            if not is_admin_invite:
                raise ValueError("This email already has access to this client.")
            restores = user_by_email(db, email)
            if restores is None or restores.id != already.user_id:
                # The claim and the address disagree; never guess which login
                # a password link should open.
                raise ValueError(
                    "This client's portal login doesn't match this email. "
                    "Contact support before re-inviting."
                )

    for prior in (
        db.query(PortalInvite)
        .filter(PortalInvite.writer_id == writer_id, PortalInvite.email == email)
        .all()
    ):
        if prior.is_active(now):
            prior.revoked_at = now

    raw = secrets.token_urlsafe(32)
    invite = PortalInvite(
        writer_id=writer_id,
        email=email,
        token_hash=_hash(raw),
        role=role,
        invited_by_user_id=invited_by_user_id,
        is_admin_invite=is_admin_invite,
        expires_at=now + timedelta(days=INVITE_TTL_DAYS),
        restores_user_id=restores.id if restores else None,
        restores_stamp=password_stamp(restores.hashed_password) if restores else None,
    )
    db.add(invite)
    db.commit()
    return invite, raw


def get_active_invite(db: Session, raw_token: str) -> Optional[PortalInvite]:
    inv = (
        db.query(PortalInvite)
        .filter(PortalInvite.token_hash == _hash(raw_token))
        .first()
    )
    if inv is None or not inv.is_active(datetime.now()):
        return None
    return inv


def inactive_reason(db: Session, raw_token: str) -> Optional[str]:
    """Why a real but unusable invite cannot be used: 'used' when the client's
    portal is already set up (this link was accepted, or a newer one for the
    same client and address was), else 'expired' or 'revoked'. None when the
    token was never issued. Says nothing beyond what the link holder can
    already do with it."""
    inv = (
        db.query(PortalInvite)
        .filter(PortalInvite.token_hash == _hash(raw_token))
        .first()
    )
    if inv is None:
        return None
    if inv.accepted_at is not None:
        return "used"
    if inv.restores_user_id is not None:
        # A re-invite exists precisely because the portal is set up, so "your
        # portal is set up, sign in" would send them back where they were stuck.
        return "revoked" if inv.revoked_at is not None else "expired"
    contact = db.query(Contact).filter(Contact.email == inv.email).first()
    if contact is not None and (
        db.query(WriterContact)
        .filter(
            WriterContact.writer_id == inv.writer_id,
            WriterContact.contact_id == contact.id,
            WriterContact.user_id.isnot(None),
        )
        .first()
        is not None
    ):
        return "used"
    if inv.revoked_at is not None:
        return "revoked"
    return "expired"


def restorable_login(db: Session, inv: PortalInvite) -> Optional[User]:
    """The login a re-invite recovers, or None when the link must no longer
    open it: the password changed since it was sent (by a reset, a sign-in
    change, or another re-invite link), the address now belongs to a different
    login, or the login no longer holds this client."""
    if inv.restores_user_id is None:
        return None
    user = db.get(User, inv.restores_user_id)
    if user is None or password_stamp(user.hashed_password) != inv.restores_stamp:
        return None
    owner = user_by_email(db, inv.email)
    if owner is None or owner.id != user.id:
        return None
    contact = db.query(Contact).filter(Contact.email == inv.email).first()
    if contact is None:
        return None
    holds = (
        db.query(WriterContact)
        .filter(
            WriterContact.writer_id == inv.writer_id,
            WriterContact.contact_id == contact.id,
            WriterContact.user_id == user.id,
        )
        .first()
    )
    return user if holds is not None else None


def _restore_login(db: Session, inv: PortalInvite, password: Optional[str], bcrypt_context):
    """Redeem a re-invite: set a new password on the existing login. Nothing
    else changes: the username stays, and so does every client the login
    holds. Changing the password also signs out its other sessions, since
    session tokens carry the password stamp."""
    user = restorable_login(db, inv)
    if user is None:
        raise ValueError("invalid or expired invite")
    if not password:
        raise ValueError("password required to set a new password")
    contact = db.query(Contact).filter(Contact.email == inv.email).first()
    user.hashed_password = bcrypt_context.hash(password)
    user.activated = True
    inv.accepted_at = datetime.now()
    db.commit()
    return contact, user, inv


_STATE_RANK = {"none": 0, "pending": 1, "active": 2}


def contact_states(links, invites, now: Optional[datetime] = None) -> List[dict]:
    """Where each contact on ONE client stands with that client's portal.

    `links` is that client's [(WriterContact, Contact)], `invites` its
    PortalInvites. Returns one entry per address, {email, role, state}, state:

    - "active":  this address can already get into this client's portal — the
      link carries its login, or an invite to it was accepted;
    - "pending": an unexpired, unrevoked invite to it is out;
    - "none":    never invited, or every invite to it lapsed.

    Judged per address, not per client: the primary having claimed the portal
    says nothing about whether the client's attorney has been asked. Pure (no
    queries) so the roster can call it for hundreds of rows it already loaded.
    """
    now = now or datetime.now()
    by_email = {}
    for inv in invites:
        by_email.setdefault((inv.email or "").strip().lower(), []).append(inv)

    out = {}
    for link, contact in links:
        email = (contact.email or "").strip().lower()
        if not email:
            continue
        mine = by_email.get(email, [])
        if link.user_id is not None or any(i.accepted_at is not None for i in mine):
            state = "active"
        elif any(i.is_active(now) for i in mine):
            state = "pending"
        else:
            state = "none"
        prev = out.get(email)
        if prev is None:
            out[email] = {"email": email, "role": link.role, "state": state}
            continue
        # The same address twice on one client: keep what it can already do,
        # and the primary role if either link has it.
        if _STATE_RANK[state] > _STATE_RANK[prev["state"]]:
            prev["state"] = state
        if link.role == ContactRole.PRIMARY:
            prev["role"] = link.role
    return list(out.values())


def contact_invite_states(db: Session, writer_id: int, now: Optional[datetime] = None) -> List[dict]:
    """contact_states for one client, loading its links and invites."""
    links = (
        db.query(WriterContact, Contact)
        .join(Contact, WriterContact.contact_id == Contact.id)
        .filter(WriterContact.writer_id == writer_id)
        .order_by(WriterContact.id)
        .all()
    )
    invites = db.query(PortalInvite).filter(PortalInvite.writer_id == writer_id).all()
    return contact_states(links, invites, now)


def revoke_invite(db: Session, invite_id: int) -> None:
    inv = db.get(PortalInvite, invite_id)
    if inv is None:
        raise ValueError("invite not found")
    if inv.is_active(datetime.now()):
        inv.revoked_at = datetime.now()
        db.commit()


class InviteAuthRequired(Exception):
    """The invite is valid but the caller has not proven they own the account."""


def user_by_email(db: Session, email: str) -> Optional[User]:
    """The login for an address, matched the way email actually works.

    Invites lowercase the address they are issued to; signup stores whatever
    case the person typed. So somebody who registered as "Name@example.com"
    was invisible to a lookup for "name@example.com", and the invite screen
    concluded they had no login and offered to create one — asking an existing
    account holder to choose a password, which is exactly what they reported.

    Deterministic when two rows already differ only by case: oldest wins, so
    the same account is chosen every time rather than alternating.
    """
    target = (email or "").strip().lower()
    if not target:
        return None
    return (
        db.query(User)
        .filter(func.lower(User.email) == target)
        .order_by(User.id)
        .first()
    )


def accept_invite(
    db: Session,
    raw_token: str,
    password: Optional[str],
    bcrypt_context,
    authenticated_email: Optional[str] = None,
    username: Optional[str] = None,
) -> Tuple[Contact, User, PortalInvite]:
    """Redeem a token: create the login for THIS client and mark it accepted.

    Identity is per client, not per mailbox. Every acceptance mints its own
    login — its own username, its own password — and attaches it to the
    (writer, contact) link. The same manager claiming three writers ends up
    with three logins from one inbox, and signing into any one of them shows
    that client alone.

    That also removes a whole class of takeover: an invite never touches an
    existing account, so being forwarded a link cannot mint a session as
    somebody who already has one. The link is only ever good for the client it
    names, and only once.

    `username` defaults to the client's name and is the identity someone signs
    in with; it must be free, or UsernameTaken is raised for the caller to ask
    again.
    """
    inv = get_active_invite(db, raw_token)
    if inv is None:
        raise ValueError("invalid or expired invite")

    if inv.restores_user_id is not None:
        return _restore_login(db, inv, password, bcrypt_context)

    email = inv.email
    contact = db.query(Contact).filter(Contact.email == email).first()
    if contact is None:
        contact = Contact(email=email)
        db.add(contact)
        db.flush()

    writer = db.get(Writer, inv.writer_id)

    existing = (
        db.query(WriterContact)
        .filter(
            WriterContact.writer_id == inv.writer_id,
            WriterContact.contact_id == contact.id,
            WriterContact.user_id.isnot(None),
        )
        .first()
    )
    if existing is not None:
        raise ValueError("this client's portal has already been claimed by that email")

    # ONE LOGIN PER ADDRESS, holding every client that address has claimed.
    #
    # Somebody who is both a client and a commission partner, or who holds
    # several catalogs, signs in once and switches between them. Minting a
    # separate login per claim made that impossible: each account could only
    # ever see the one client it was created for.
    #
    # What does NOT change is that an invite link is not proof of identity. The
    # token says which mailbox was invited; it must never be enough to act as an
    # account that already exists, or anyone forwarded a link could take it
    # over. So an existing login has to be proved before a client is added to
    # it, either by already being signed in as that address or by its password.
    user = user_by_email(db, email)

    if user is None:
        if not password:
            raise ValueError("password required to create a login")
        chosen = (username or "").strip()
        if chosen:
            clash = db.query(User).filter(User.username == chosen).first()
            if clash is not None:
                raise UsernameTaken(f"The username {chosen!r} is taken. Pick another.")
        else:
            chosen = suggested_username(db, writer.canonical_name if writer else email)
        user = User(
            email=email,
            username=chosen,
            hashed_password=bcrypt_context.hash(password),
            activated=True,
            royalty_per_stream=0,
        )
        db.add(user)
        db.flush()
    else:
        already_signed_in = bool(
            authenticated_email
            and authenticated_email.strip().lower() == (email or "").strip().lower()
        )
        if not already_signed_in:
            if not password:
                raise InviteAuthRequired(
                    "This email already has an account. Sign in, or enter its "
                    "password, to add this client to it."
                )
            if not user.hashed_password:
                # OAuth-only account: no password to check, so the only proof
                # available is being signed in as it.
                raise InviteAuthRequired(
                    "This account signs in with Google. Sign in first, then open "
                    "the invite link."
                )
            try:
                valid = bcrypt_context.verify(password, user.hashed_password)
            except Exception:  # malformed/legacy hash must never authenticate
                valid = False
            if not valid:
                raise InviteAuthRequired("Incorrect password for this account.")

    # Keep the address book pointing at a login for backwards compatibility;
    # the authority on who claimed what is the link below.
    if contact.user_id is None:
        contact.user_id = user.id

    link = (
        db.query(WriterContact)
        .filter(
            WriterContact.writer_id == inv.writer_id,
            WriterContact.contact_id == contact.id,
        )
        .first()
    )
    if link is None:
        link = WriterContact(
            writer_id=inv.writer_id, contact_id=contact.id, role=inv.role
        )
        db.add(link)
        db.flush()
    # THE claim. Everything the portal scopes on reads this, so a login only
    # ever reaches the client it was created for.
    link.user_id = user.id

    inv.accepted_at = datetime.now()
    db.commit()
    return contact, user, inv
