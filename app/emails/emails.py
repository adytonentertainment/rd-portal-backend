import os
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate
from functools import lru_cache
from smtplib import SMTP
from urllib.parse import urljoin
from html import escape as _esc

import jinja2
from app.logger.logger import get_logger
from app.models import User
from app.emails.providers import get_provider
from app.settings import get_settings
from app.utils.password_stamp import password_stamp
from itsdangerous import URLSafeTimedSerializer

settings = get_settings()


logger = get_logger("emails")


class EMail:
    # uses the same api as the gmail service
    def __init__(self):
        # connect to smtp server
        self.email = settings.email_username
        self.server = settings.email_server
        self.port = settings.email_port
        self.password = settings.email_password
        # Who the recipient sees. Configurable separately from the SMTP login so
        # the sending address can change without touching code — set EMAIL_FROM
        # and EMAIL_FROM_NAME. Note the envelope sender stays the authenticated
        # mailbox; a From: the provider has not authorised will fail SPF/DKIM.
        self.from_email = settings.email_from or settings.email_username
        # Falls back to the From address, so behaviour is unchanged until
        # EMAIL_REPLY_TO is actually set.
        self.reply_to = settings.email_reply_to or None
        self.from_name = settings.email_from_name

        self.serializer = URLSafeTimedSerializer(settings.secret_key)
        self.jinja = jinja2.Environment()

        # Template paths (use absolute path to work on any environment)
        self.template_path = os.path.join(os.path.dirname(__file__), "templates", "email_template.html")
        self.activation_template_path = os.path.join(os.path.dirname(__file__), "templates", "activation_email_template.html")

    def _strip_html_to_plain(self, html):
        """Convert HTML to plain text for multipart/alternative."""
        import re
        # Drop what is markup furniture rather than message. Stripping tags
        # alone leaves the CONTENTS of <style> behind, so the plain part —
        # the one phone clients and spam filters actually read — opened with
        # 60 lines of CSS before reaching a word of the email.
        text = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', '', html)
        text = re.sub(r'(?is)<head[^>]*>.*?</head>', '', text)
        text = re.sub(r'<br\s*/?>', '\n', text)
        text = re.sub(r'<a[^>]+href="([^"]*)"[^>]*>[^<]*</a>', r'\1', text)
        text = re.sub(r'<[^>]+>', '', text)
        text = re.sub(r'&nbsp;', ' ', text)
        text = re.sub(r'&amp;', '&', text)
        text = re.sub(r'&copy;', '(c)', text)
        text = re.sub(r'&quot;', '"', text)
        text = re.sub(r'&#\d+;', '', text)
        # Table-based email markup is indented a dozen levels deep, and that
        # indentation survives tag-stripping as leading whitespace on every
        # line.
        text = '\n'.join(line.strip() for line in text.split('\n'))
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()

    def _blocked_by_allowlist(self, receiver_email: str) -> bool:
        """True when EMAIL_ALLOWLIST is set and this recipient is not on it.

        Enforced here because this is the single point every email in the system
        passes through, so nothing can route around it by calling a provider
        directly.

        Dropping is deliberate rather than raising: a password reset that
        refuses to send would surface to the user as a broken portal, and the
        caller cannot do anything useful with the failure. The drop is logged
        at warning level so it is visible in the service logs.
        """
        raw = (settings.email_allowlist or "").strip()
        if not raw:
            return False
        allowed = {a.strip().lower() for a in raw.split(",") if a.strip()}
        if (receiver_email or "").strip().lower() in allowed:
            return False
        logger.warning(
            f"EMAIL_ALLOWLIST active: dropped mail to {receiver_email}"
        )
        return True

    def send_email(self, receiver_email, receiver_name, subject, message):
        import uuid

        # Safety catch before anything is built or sent.
        if self._blocked_by_allowlist(receiver_email):
            return
        to_addr = f"{receiver_name} <{receiver_email}>"
        from_addr = f"{self.from_name} <{self.from_email}>"

        # Extract sender domain for Message-ID
        sender_domain = (
            self.from_email.split("@")[-1] if "@" in self.from_email else "verax.app"
        )

        # Create multipart/alternative message (plain text + HTML)
        mimeMessage = MIMEMultipart("alternative")
        mimeMessage["To"] = to_addr
        mimeMessage["Subject"] = subject
        mimeMessage["From"] = from_addr
        mimeMessage["Reply-To"] = self.reply_to or f"{self.from_name} <{self.from_email}>"
        mimeMessage["Date"] = formatdate(localtime=True)
        mimeMessage["Message-ID"] = f"<{uuid.uuid4()}@{sender_domain}>"
        mimeMessage["MIME-Version"] = "1.0"

        # Plain text version (must come first in multipart/alternative)
        plain_text = self._strip_html_to_plain(message)
        mimeMessage.attach(MIMEText(plain_text, "plain"))

        # HTML version
        mimeMessage.attach(MIMEText(message, "html"))

        try:
            # A transactional provider, when one is configured. Falls through to
            # the original SMTP mailbox otherwise, so nothing changes until the
            # config does.
            provider = get_provider()
            if provider is not None:
                provider.send(
                    sender=from_addr,
                    to=receiver_email,
                    subject=subject,
                    html=message,
                    text=plain_text,
                    reply_to=self.reply_to,
                )
                print(f"✓ Email sent to {receiver_email} via {provider.name}")
                return

            # Fail with the CAUSE, not a symptom. With no SMTP host configured
            # this used to call SMTP("") and surface "[Errno -2] Name or service
            # not known" — a DNS error that reads like a network fault and sends
            # you looking in the wrong place. Unset config is not a network fault.
            missing = [
                name
                for name, value in (
                    ("EMAIL_SERVER", self.server),
                    ("EMAIL_PORT", self.port),
                    ("EMAIL_USERNAME", self.email),
                    ("EMAIL_PASSWORD", self.password),
                )
                if not value
            ]
            if missing:
                raise RuntimeError(
                    "email is not configured: " + ", ".join(missing) + " unset. "
                    "No provider is configured either, so there is no way to send. "
                    "The invite itself is still valid — copy its link from the UI."
                )

            session = SMTP(self.server, self.port)
            session.connect(self.server, self.port)
            session.starttls()
            session.ehlo()
            session.login(self.email, self.password)
            session.sendmail(self.from_email, receiver_email, mimeMessage.as_string())
            session.quit()
            print(f"✓ Email sent successfully to {receiver_email}")
        except Exception as e:
            print(f"✗ FATAL ERROR sending email to {receiver_email}: {e}")
            import traceback

            traceback.print_exc()
            raise

    def send_register_email(self, user: User):
        print(f"[EMAIL] Starting send_register_email for user: {user.username} ({user.email})")
        print(f"[EMAIL] SMTP Config - Server: {self.server}, Port: {self.port}, User: {self.email}")
        token = self.serializer.dumps(user.email, salt="email-confirmation")

        button_url = urljoin(settings.base_url_backend, f"/auth/confirm-user/{token}")
        title = "Verify your email address"

        # render and send email using the activation template
        with open(self.activation_template_path) as f:
            file_content = f.read()
            template = self.jinja.from_string(file_content)
            html = template.render(
                **self._brand(),
                button_url=button_url,
            )
            self.send_email(user.email, user.username, title, html)

    def send_confirmed_email(self, user: User):
        print(f"[EMAIL] Starting send_confirmed_email for user: {user.username} ({user.email})")
        message = f"""Dear {user.username},<br><br>Your email has been verified and your Verax account is now active.<br><br>You can start exploring by choosing a plan that works for you."""
        button = "Choose a Plan"
        button_url = urljoin(settings.base_url_frontend, "/pricing")
        title = "Welcome to Verax"

        # render and send email
        with open(self.template_path) as f:
            file_content = f.read()
            template = self.jinja.from_string(file_content)
            html = template.render(
                **self._brand(),
                title=title,
                message=message,
                button=button,
                button_url=button_url,
                base_url=settings.base_url_frontend,
                            )
            self.send_email(user.email, user.username, title, html)

    def _brand(self) -> dict:
        """Publisher branding for the shared HTML shell.

        The template carries Verax defaults, which is correct for the Verax
        product and wrong for every other publisher running this code: a
        Regalias Digitales writer was getting a password reset signed "your
        Verax Team" above a "Verax UG" copyright line, for a company they have
        no relationship with.

        Only keys that are actually configured are returned, so an unset
        deployment falls through to the template's own defaults and nothing
        changes for Verax. brand_name and the signoff fall back to
        EMAIL_FROM_NAME, which every deployment already sets correctly.
        """
        out = {}

        # Identity: fall back to EMAIL_FROM_NAME, and omit entirely if there is
        # nothing to say rather than rendering a blank brand.
        brand = settings.email_brand_name or self.from_name
        if brand:
            out["brand_name"] = brand
        signoff = settings.email_signoff_name or (
            f"the {self.from_name} team" if self.from_name else None
        )
        if signoff:
            out["signoff_name"] = signoff

        # Optional text: UNSET (None) means "use the template's default";
        # EXPLICITLY EMPTY ("") means "render nothing here". Collapsing those
        # two is what left a Verax Instagram link in Regalias Digitales mail —
        # EMAIL_SOCIAL_URL="" was read as unset, so the vendor default came
        # back instead of suppressing the link.
        for key, value in (
            ("footer_text", settings.email_footer_text),
            ("social_url", settings.email_social_url),
            ("social_label", settings.email_social_label),
        ):
            if value is not None:
                out[key] = value

        # EMAIL_SHOW_SOCIAL=false blanks the link outright. The portal invite
        # already made this call for publisher mail ("no vendor social link on
        # a publisher's mail"); this lets every other template follow it.
        if not settings.email_show_social:
            out["social_url"] = ""
            out["social_label"] = ""
        return out

    def send_reset_password_email(self, user: User):
        print(f"[EMAIL] Starting send_reset_password_email for user: {user.username} ({user.email})")
        print(f"[EMAIL] SMTP Config - Server: {self.server}, Port: {self.port}, User: {self.email}")
        token = self.serializer.dumps(
            {"e": user.email, "p": password_stamp(user.hashed_password)},
            salt="auth",
        )

        message = (
            f"Dear {user.username},<br><br>You have requested a password reset. "
            "Click the button below to set a new password. "
            "This link expires in one hour and works only once."
        )
        button = "Reset Password"
        button_url = urljoin(
            settings.base_url_frontend, f"/resetPassword?token={token}"
        )
        title = "Reset your password"

        # render and send email
        with open(self.template_path) as f:
            file_content = f.read()
            template = self.jinja.from_string(file_content)
            html = template.render(
                **self._brand(),
                title=title,
                message=message,
                button=button,
                button_url=button_url,
                base_url=settings.base_url_frontend,
                            )
            self.send_email(user.email, user.username, title, html)

    def _render_and_send(self, user: User, title: str, message: str, button: str, button_url: str):
        with open(self.template_path) as f:
            template = self.jinja.from_string(f.read())
        html = template.render(
            **self._brand(),
            title=title,
            message=message,
            button=button,
            button_url=button_url,
            base_url=settings.base_url_frontend,
        )
        self.send_email(user.email, user.username, title, html)

    def admin_invite_url(self, user: User) -> str:
        """Set-password link for a newly added admin.

        Same signed token as a password reset (single use: it carries the
        password stamp), marked as an admin invite so /auth/reset-password
        accepts it for ADMIN_INVITE_MAX_AGE instead of one hour.
        """
        token = self.serializer.dumps(
            {"e": user.email, "p": password_stamp(user.hashed_password), "k": "admin_invite"},
            salt="auth",
        )
        return urljoin(settings.base_url_frontend, f"/resetPassword?token={token}&welcome=1")

    def send_admin_invite_email(self, user: User, inviter: User):
        who = _esc(inviter.username or inviter.email)
        message = (
            f"{who} added you as an administrator of the royalty portal.<br><br>"
            "Click the button below to choose your password. "
            "This link expires in 7 days and works only once.<br><br>"
            f"After that, sign in with this email address ({_esc(user.email)})."
        )
        self._render_and_send(user, "You have been added as an admin", message,
                              "Choose your password", self.admin_invite_url(user))

    def send_admin_granted_email(self, user: User, inviter: User):
        who = _esc(inviter.username or inviter.email)
        message = (
            f"Dear {_esc(user.username)},<br><br>"
            f"{who} gave your account administrator access to the royalty portal. "
            "Sign in with your existing email and password to open the admin dashboard."
        )
        self._render_and_send(user, "You now have admin access", message, "Sign in",
                              urljoin(settings.base_url_frontend, "/login"))

    # Month names for the expiry date. strftime("%B") follows the server's C
    # locale, which is English on every host we deploy to, so a Spanish email
    # would read "expires on August 31" — the one line that has to be
    # unambiguous, because after that date the link stops working.
    _MONTHS = {
        "en": ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"],
        "es": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
               "agosto", "septiembre", "octubre", "noviembre", "diciembre"],
    }

    # The publisher asked (Dec 2026) for this on every portal email: clients
    # kept trying to open the portal on a phone, and explaining it one client
    # at a time was eating their day. Both languages on every mail, the mail's
    # own language first, so a client whose language is on file wrong still
    # reads it. Wording is the publisher's, verbatim.
    _DEVICE_NOTE = {
        "en": (
            "Please be sure to use a computer / laptop (not your phone) when "
            "accessing the client portal. We recommend using Google Chrome as "
            "your browser."
        ),
        "es": (
            "Asegúrese de utilizar una computadora o un portátil (no su "
            "teléfono) al acceder al portal del cliente. Recomendamos usar "
            "Google Chrome como navegador."
        ),
    }

    @classmethod
    def device_note_html(cls, lang: str) -> str:
        first = "es" if lang == "es" else "en"
        second = "en" if first == "es" else "es"
        return (
            f"<b>{cls._DEVICE_NOTE[first]}</b><br><br>"
            f"<b>{cls._DEVICE_NOTE[second]}</b><br><br>"
        )

    def send_portal_invite_email(
        self,
        recipient_email: str,
        writer_name: str,
        accept_url: str,
        expires_at=None,
        invited_by: str = None,
        language: str = "en",
    ):
        """Invite one email address to a writer's royalty portal.

        Deliberately plain: writers get this cold, and a link to sign in and
        view money reads as phishing if it is dressed up. It names the sender,
        the catalog it is for, and when it stops working.

        Written in the recipient's language. Roughly a third of this roster is
        Spanish-speaking, and an English-only email asking someone to click
        through to their earnings is the kind of thing people correctly delete.
        Unknown or unsupported codes fall back to English rather than failing —
        an invite in the wrong language still beats no invite.
        """
        lang = (language or "en").lower()[:2]
        if lang not in ("en", "es"):
            lang = "en"

        sender = invited_by or self.from_name
        # Escaped for the HTML body: names and addresses come from imported data.
        writer_html, sender_html, email_html = _esc(writer_name), _esc(sender), _esc(recipient_email)

        expiry = ""
        if expires_at is not None:
            month = self._MONTHS[lang][expires_at.month - 1]
            when = (
                f"{month} {expires_at.day}, {expires_at.year}"
                if lang == "en"
                else f"{expires_at.day} de {month} de {expires_at.year}"
            )
            expiry = (
                f"<br><br>This link expires on {when} and can only be used once."
                if lang == "en"
                else f"<br><br>Este enlace vence el {when} y solo puede usarse una vez."
            )

        if lang == "es":
            title = f"Su portal de regalías para {writer_name} — {sender}"
            message = (
                f"{sender_html} le invita a acceder al portal de regalías de "
                f"<b>{writer_html}</b>, donde a partir de ahora estarán sus "
                f"estados de cuenta, disponibles cuando los necesite.<br><br>"
                f"Allí puede:<br>"
                f"• consultar cada estado de cuenta por período, con los "
                f"totales que respaldan cada pago<br>"
                f"• ver lo que generó cada canción, por fuente y por "
                f"territorio<br>"
                f"• descargar los documentos originales cuando quiera<br><br>"
                f"Use el botón de abajo para abrir su portal y elegir una "
                f"contraseña. Su acceso queda vinculado a esta dirección, "
                f"{email_html}.{expiry}<br><br>"
                f"{self.device_note_html('es')}"
                f"La forma en que se le paga no cambia: el portal es donde vive "
                f"la documentación que respalda esos pagos.<br><br>"
                f"Si no esperaba este mensaje, puede ignorarlo. Si lo esperaba "
                f"pero algo no le parece correcto, consulte con {sender_html} antes "
                f"de iniciar sesión."
            )
            button = "Abrir su portal"
        else:
            title = f"Your royalty portal for {writer_name} — {sender}"
            message = (
                f"{sender_html} has invited you to access the royalty portal for "
                f"<b>{writer_html}</b> — where your royalty statements now "
                f"live, available whenever you want to look at them.<br><br>"
                f"Inside you can:<br>"
                f"• read each statement by period, with the totals behind "
                f"every payment<br>"
                f"• see what each song earned, by source and by territory<br>"
                f"• download the original statement documents at any time"
                f"<br><br>"
                f"Use the button below to open your portal and choose a "
                f"password. Your access is tied to this address, "
                f"{email_html}.{expiry}<br><br>"
                f"{self.device_note_html('en')}"
                f"How you get paid does not change — the portal is where the "
                f"paperwork behind those payments lives.<br><br>"
                f"If you were not expecting this email, you can ignore it. If "
                f"you were expecting it but something here looks wrong, check "
                f"with {sender_html} before signing in."
            )
            button = "Open your portal"

        with open(self.template_path) as f:
            template = self.jinja.from_string(f.read())
            # Brand the mail as the PUBLISHER, not as the software. The
            # recipient has a relationship with Regalias Digitales, not with
            # Verax; a VERAX wordmark over "your Verax Team" on a mail about
            # their royalties is the thing that gets it reported as phishing.
            year = expires_at.year if expires_at is not None else datetime.now().year
            html = template.render(
                # No _brand() here: the invite derives its branding from the
                # publisher record for this writer, which is more specific than
                # the deployment-wide default.
                title=_esc(title),
                message=message,
                button=button,
                button_url=accept_url,
                base_url=settings.base_url_frontend,
                brand_name=_esc(sender.upper()),
                # No vendor social link on a publisher's mail. Other templates
                # that omit this keep the existing default.
                social_url="",
                signoff="Kind regards," if lang == "en" else "Atentamente,",
                signoff_name=(
                    f"the {sender_html} team" if lang == "en" else f"el equipo de {sender_html}"
                ),
                footer_text=(
                    f"Copyright &copy; {year} {sender_html}. All rights reserved."
                    if lang == "en"
                    else f"Copyright &copy; {year} {sender_html}. Todos los derechos reservados."
                ),
            )
            # The recipient has no account yet, so there is no username to
            # address them by — the mailbox itself is the name we know.
            self.send_email(recipient_email, recipient_email, title, html)

    def period_words(self, period_code: str, language: str = "en") -> str:
        """`PUB26H1` -> "January–June 2026" / "enero–junio de 2026"."""
        from app.services.distribution.periods import parse_period

        lang = "es" if (language or "").lower().startswith("es") else "en"
        parsed = parse_period(period_code)
        if parsed is None:
            return period_code
        year, start, end = parsed
        first, last = self._MONTHS[lang][start - 1], self._MONTHS[lang][end - 1]
        return f"{first}–{last} {year}" if lang == "en" else f"{first}–{last} de {year}"

    @staticmethod
    def _join_names(names, lang: str) -> str:
        names = [n for n in names if n]
        if len(names) <= 1:
            return names[0] if names else ""
        conj = " and " if lang == "en" else " y "
        return ", ".join(names[:-1]) + conj + names[-1]

    def send_statements_ready_email(
        self,
        recipient_email: str,
        writer_names,
        period_code: str,
        portal_url: str,
        sender: str = None,
        language: str = "en",
    ):
        """Tell a portal contact that new statements are ready.

        Sent when an admin notifies a reporting period. Deliberately carries no
        amounts: the figures stay behind the portal login, and a mail about
        someone's royalties that quotes them is both a leak and a phishing
        template. Same plain, publisher-branded shape as the invite.
        """
        lang = (language or "en").lower()[:2]
        if lang not in ("en", "es"):
            lang = "en"
        sender = sender or self.from_name
        names = self._join_names(writer_names, lang)
        period = self.period_words(period_code, lang)
        # Names come from imported client data: escape them in the HTML so a
        # name can never inject markup or links into a mail writers trust.
        names_html, sender_html = _esc(names), _esc(sender)

        if lang == "es":
            title = f"Nuevos estados de cuenta disponibles: {names} — {period}"
            message = (
                f"Ya están disponibles en su portal los nuevos estados de cuenta "
                f"de regalías de <b>{names_html}</b>, correspondientes a {period}."
                f"<br><br>"
                f"Inicie sesión para ver cada estado de cuenta, lo que generó cada "
                f"canción por fuente y por territorio, y para descargar los "
                f"documentos originales.<br><br>"
                f"{self.device_note_html('es')}"
                f"Por seguridad, este correo no incluye montos: solo se muestran "
                f"dentro de su portal.<br><br>"
                f"Si algo no le parece correcto, responda a este correo."
            )
            button = "Ver estados de cuenta"
        else:
            title = f"New royalty statements ready: {names} — {period}"
            message = (
                f"New royalty statements for <b>{names_html}</b>, covering {period}, "
                f"are now available in your portal.<br><br>"
                f"Sign in to read each statement, see what each song earned by "
                f"source and territory, and download the original documents."
                f"<br><br>"
                f"{self.device_note_html('en')}"
                f"For your security, this email does not include amounts: they "
                f"are only shown inside your portal.<br><br>"
                f"If something here looks wrong, reply to this email."
            )
            button = "View statements"

        with open(self.template_path) as f:
            template = self.jinja.from_string(f.read())
            html = template.render(
                title=_esc(title),
                message=message,
                button=button,
                button_url=portal_url,
                base_url=settings.base_url_frontend,
                brand_name=_esc(sender.upper()),
                social_url="",
                signoff="Kind regards," if lang == "en" else "Atentamente,",
                signoff_name=(
                    f"the {sender_html} team" if lang == "en" else f"el equipo de {sender_html}"
                ),
                footer_text=(
                    f"Copyright &copy; {datetime.now().year} {sender_html}. All rights reserved."
                    if lang == "en"
                    else f"Copyright &copy; {datetime.now().year} {sender_html}. Todos los derechos reservados."
                ),
            )
            self.send_email(recipient_email, recipient_email, title, html)

    def send_claim_email(self, user: User, artist, title, message):
        message = f"""The user {user.username} has sent us a claim request.<br><br>
        Artist: {artist}<br><br>
        Title: {title}<br><br>
        Message: {message}
        """
        title = f"[CLAIM REQUEST] User {user.username} wants to claim a song"

        # render and send email
        with open(self.template_path) as f:
            file_content = f.read()
            template = self.jinja.from_string(file_content)
            html = template.render(
                **self._brand(),
                title=title,
                message=message,
                base_url=settings.base_url_frontend,
                            )

            # send email to ourselves to receive customers message
            self.send_email(settings.contact_email, user.username, title, html)


def get_email_client():
    return EMail()
