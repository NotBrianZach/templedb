"""EmailService — SMTP sender for autonomous agent check-ins.

Reads SMTP credentials from the age-encrypted secret store on the
`templedb` project under profile 'default'. Decryption is
non-interactive: it uses whichever age identity file it can find on
disk without any TTY prompt. If no key file is available, sending
fails with a clear error and the notification row is marked
send_error='no age key file'.

Expected secrets (all under project=templedb, profile=default):

    SMTP_HOST         e.g. smtp.gmail.com
    SMTP_PORT         e.g. 587
    SMTP_USER         SMTP AUTH username
    SMTP_PASSWORD     SMTP AUTH password / app password
    SMTP_FROM         From: header (defaults to SMTP_USER)
    NOTIFY_TO_EMAIL   Recipient inbox for agent check-ins

Set them with (the value is POSITIONAL -- there is no --value flag, and
--keys is required):

    templedb env secret set templedb SMTP_HOST smtp.gmail.com \
        --keys age-key,templedb-primary
    templedb env secret set templedb SMTP_PORT 587 --keys age-key,templedb-primary
    templedb env secret set templedb SMTP_USER you@gmail.com \
        --keys age-key,templedb-primary
    templedb env secret set templedb SMTP_PASSWORD <app-password> \
        --keys age-key,templedb-primary
    templedb env secret set templedb NOTIFY_TO_EMAIL you@gmail.com \
        --keys age-key,templedb-primary

Pick the --keys carefully: this module decrypts WITHOUT a TTY, so a
secret encrypted only to a yubikey recipient can never be read here, and
the notification silently stays queued. `age-key` is the safe default --
its private key is in both candidate identity files
(~/.config/sops/age/keys.txt and ~/.age/key.txt), so decryption works
whichever one _age_key_file() finds first. Listing templedb-primary too
costs nothing and survives the loss of either file.

With Gmail, SMTP_PASSWORD must be a 16-character App Password from
myaccount.google.com/apppasswords (requires 2-Step Verification). The
normal account password is rejected for SMTP AUTH.

A refused password stops the drain. The scheduled drain then leaves the
server alone until one of the SMTP secrets changes or a day has passed;
`templedb ai agent notify test` and `notify drain` always try.
"""
import hashlib
import json
import os
import smtplib
import ssl
import subprocess
import time
from email.message import EmailMessage
from typing import Optional

from db_utils import execute, query_all, query_one
from services.base import BaseService


REQUIRED_KEYS = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "NOTIFY_TO_EMAIL")
DEFAULT_PROJECT_SLUG = "templedb"
DEFAULT_PROFILE = "default"

# Where a refused login is remembered between scheduled drains.
REFUSED_KEY = "email.login_refused"
REFUSED_RETRY_S = 24 * 3600

# More unsent mail than this from before yesterday goes out as one
# message with a list, rather than as a flood of old news.
DIGEST_OVER = 5

# What a server answers when it will not have this user and password.
_REFUSED_CODES = (534, 535)


class EmailConfigError(RuntimeError):
    """Raised when SMTP config can't be read or decrypted."""


class EmailLoginRefused(EmailConfigError):
    """The server will not accept SMTP_USER with SMTP_PASSWORD."""


def _login(server, user: str, password: str) -> None:
    """Log in, and keep the server's own reason when it refuses.

    `smtplib.login` tries every mechanism in turn. Gmail hangs up after
    the first refusal, so the second try fails with "Connection
    unexpectedly closed" and the 535 that explained it is lost.
    """
    server.ehlo_or_helo_if_needed()
    offered = server.esmtp_features.get("auth", "").upper().split()
    server.user, server.password = user, password
    last = None
    for mechanism, respond in (("PLAIN", server.auth_plain),
                               ("LOGIN", server.auth_login),
                               ("CRAM-MD5", server.auth_cram_md5)):
        if mechanism not in offered:
            continue
        try:
            code, reply = server.auth(mechanism, respond)
        except smtplib.SMTPAuthenticationError as e:
            if e.smtp_code in _REFUSED_CODES:
                reason = (e.smtp_error or b"").decode(errors="replace")
                raise EmailLoginRefused(
                    f"the mail server refused SMTP_USER/SMTP_PASSWORD: "
                    f"{e.smtp_code} {' '.join(reason.split())}"
                ) from e
            last = e
            continue
        if code in (235, 503):  # accepted, or already logged in
            return
    raise last or smtplib.SMTPNotSupportedError(
        "the mail server offers no login method this can use")


def _age_key_file() -> Optional[str]:
    """Return the first existing age identity file, or None.

    Non-interactive: no prompts, no fallback to yubikey/passphrase —
    those need a human. The scheduler / drain worker never has one.
    """
    candidates = [
        os.environ.get("TEMPLEDB_AGE_KEY_FILE"),
        os.environ.get("SOPS_AGE_KEY_FILE"),
        os.path.expanduser("~/.config/sops/age/keys.txt"),
        os.path.expanduser("~/.age/key.txt"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _age_decrypt_noninteractive(encrypted: bytes) -> bytes:
    key_file = _age_key_file()
    if not key_file:
        raise EmailConfigError(
            "no age key file found — set TEMPLEDB_AGE_KEY_FILE or place "
            "an identity at ~/.config/sops/age/keys.txt so the drain "
            "worker can decrypt SMTP secrets without a prompt"
        )
    try:
        proc = subprocess.run(
            ["age", "-d", "-i", key_file],
            input=encrypted,
            capture_output=True,
            check=True,
        )
    except FileNotFoundError:
        raise EmailConfigError("`age` binary not on PATH")
    except subprocess.CalledProcessError as e:
        raise EmailConfigError(
            f"age decryption failed: {e.stderr.decode(errors='replace').strip()}"
        )
    return proc.stdout


class EmailService(BaseService):
    """Send agent check-in emails via SMTP.

    Credentials live in the age-encrypted secret store; see module
    docstring for the expected key set.
    """

    def __init__(self,
                 project_slug: str = DEFAULT_PROJECT_SLUG,
                 profile: str = DEFAULT_PROFILE):
        super().__init__()
        self.project_slug = project_slug
        self.profile = profile
        self._config_cache: Optional[dict] = None

    def load_config(self) -> dict:
        """Return decrypted SMTP config dict. Cached per instance.

        Raises EmailConfigError if the project doesn't exist, required
        keys are missing, or decryption fails.
        """
        if self._config_cache is not None:
            return self._config_cache

        project = query_one(
            "SELECT id FROM projects WHERE slug = ?", (self.project_slug,)
        )
        if not project:
            raise EmailConfigError(
                f"project '{self.project_slug}' not found — "
                f"import it or override project_slug"
            )

        rows = self.query_all_secrets(project["id"], self.profile)
        missing = [k for k in REQUIRED_KEYS if k not in rows]
        if missing:
            raise EmailConfigError(
                f"missing SMTP secrets on {self.project_slug}/{self.profile}: "
                f"{', '.join(missing)}. See src/services/email_service.py "
                f"module docstring for the setup commands."
            )

        rows.setdefault("SMTP_PORT", "587")
        rows.setdefault("SMTP_FROM", rows["SMTP_USER"])
        self._config_cache = rows
        return rows

    def query_all_secrets(self, project_id: int, profile: str) -> dict:
        """Decrypt all text secrets for a project+profile."""
        rows = query_all(
            """SELECT sb.secret_name, sb.secret_blob
                 FROM project_secret_blobs psb
                 JOIN secret_blobs sb ON psb.secret_blob_id = sb.id
                WHERE psb.project_id = ? AND psb.profile = ?
                  AND sb.content_type = 'application/text'""",
            (project_id, profile),
        )
        out = {}
        for row in rows:
            try:
                out[row["secret_name"]] = _age_decrypt_noninteractive(
                    row["secret_blob"]
                ).decode("utf-8").rstrip("\n")
            except EmailConfigError:
                raise
        return out

    def _connect(self):
        """An open connection, encrypted and logged in."""
        cfg = self.load_config()
        port = int(cfg["SMTP_PORT"])
        host = cfg["SMTP_HOST"]
        context = ssl.create_default_context()
        # 465 = implicit TLS; anything else uses STARTTLS.
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
        try:
            if port != 465:
                server.starttls(context=context)
            _login(server, cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
        except BaseException:
            server.close()
            raise
        return server

    def _message(self, subject: str, body_md: str,
                 to: Optional[str] = None) -> EmailMessage:
        cfg = self.load_config()
        msg = EmailMessage()
        # A header cannot hold a line break, and setting one raises.
        msg["Subject"] = " ".join((subject or "").split())
        msg["From"] = cfg["SMTP_FROM"]
        msg["To"] = to or cfg["NOTIFY_TO_EMAIL"]
        msg.set_content(body_md or "")
        return msg

    def send(self, subject: str, body_md: str,
             to: Optional[str] = None) -> None:
        """Synchronously send one email. Raises on failure."""
        msg = self._message(subject, body_md, to)
        with self._connect() as server:
            server.send_message(msg)

    def _config_mark(self) -> str:
        """Changes when an SMTP secret does. Made from the encrypted
        values, so it says nothing about the plain ones."""
        rows = query_all(
            """SELECT sb.secret_name, sb.secret_blob
                 FROM project_secret_blobs psb
                 JOIN secret_blobs sb ON psb.secret_blob_id = sb.id
                 JOIN projects p ON p.id = psb.project_id
                WHERE p.slug = ? AND psb.profile = ?
                  AND sb.secret_name IN
                      ('SMTP_HOST', 'SMTP_PORT', 'SMTP_USER', 'SMTP_PASSWORD')
             ORDER BY sb.secret_name, sb.id""",
            (self.project_slug, self.profile),
        )
        mark = hashlib.sha256()
        for row in rows:
            blob = row["secret_blob"]
            blob = blob.encode() if isinstance(blob, str) else bytes(blob)
            mark.update(row["secret_name"].encode() + b"\0" + blob + b"\0")
        return mark.hexdigest()

    def _check_not_refused(self) -> None:
        """Raise if these same secrets were refused in the last day."""
        row = query_one("SELECT value FROM system_config WHERE key = ?",
                        (REFUSED_KEY,))
        try:
            refused = json.loads(row["value"]) if row else {}
            waiting = (refused.get("mark") == self._config_mark()
                       and time.time() - refused["at"] < REFUSED_RETRY_S)
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        if waiting:
            raise EmailLoginRefused(
                f"{refused.get('error')} -- not trying again until the SMTP "
                f"secrets change or a day has passed; "
                f"`templedb ai agent notify test` tries now")

    def _remember_refusal(self, error: Exception) -> None:
        execute(
            """INSERT INTO system_config (key, value, description)
               VALUES (?, ?, 'Last refused SMTP login; see email_service.py')
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (REFUSED_KEY, json.dumps({"at": time.time(),
                                      "mark": self._config_mark(),
                                      "error": str(error)})),
        )

    @staticmethod
    def _digest(rows) -> tuple:
        """Subject and body of the one message that stands for `rows`."""
        lines = [f"{row['created_at']}  #{row['id']}  [{row['kind']}]  "
                 f"{' '.join((row['subject'] or '').split())}" for row in rows]
        return (
            f"TempleDB: {len(rows)} older notifications",
            "These could not be sent when they were written.\n"
            "Read one in full with: templedb ai agent notify show <number>\n\n"
            + "\n".join(lines) + "\n",
        )

    def drain(self, limit: int = 50, force: bool = True) -> dict:
        """Send unsent rows. Returns {'sent': N, 'failed': M, 'errors': [...]}.

        One connection carries them all. Rows never tried go first, and
        the newest of those, so one bad message or an old backlog cannot
        hold up today's. A large backlog goes last, as one digest.

        A message the server rejects is recorded on its row and the rest
        go on. Raises EmailConfigError, with every row left unsent, when
        nothing can be sent: no key file, missing secrets, or a refused
        login. With `force=False`, for callers on a timer, a login that
        was refused is not repeated (see `_check_not_refused`).
        """
        from agent import store as _store

        # Fail fast on config so the caller sees why nothing sent.
        self.load_config()
        if not force:
            self._check_not_refused()

        old = _store.list_old_notifications_to_send()
        if len(old) <= DIGEST_OVER:
            old = []
        in_digest = {row["id"] for row in old}
        rows = [row for row in
                _store.list_notifications_to_send(limit=limit + len(old))
                if row["id"] not in in_digest][:limit]
        mails = [([row], row["subject"], row["body_md"]) for row in rows]
        if old:
            mails.append((old, *self._digest(old)))

        sent = 0
        failed = 0
        errors = []
        if not mails:
            return {"sent": sent, "failed": failed, "errors": errors}

        try:
            server = self._connect()
        except EmailLoginRefused as e:
            self._remember_refusal(e)
            _store.note_notifications_unsent(e)
            raise
        except (OSError, smtplib.SMTPException) as e:
            # No message was at fault, so none is charged an attempt.
            _store.note_notifications_unsent(e)
            raise EmailConfigError(f"cannot reach the mail server: {e}") from e

        try:
            for group, subject, body in mails:
                ids = [row["id"] for row in group]
                try:
                    server.send_message(self._message(subject, body))
                except Exception as e:
                    for row_id in ids:
                        _store.mark_notification_send_failed(row_id, e)
                    failed += len(ids)
                    errors.append({"id": ids[0], "error": str(e)})
                    self.logger.error(f"email send failed id={ids[0]}: {e}")
                    # SMTPException is an OSError too, so a mere
                    # rejection has to be told from a lost connection.
                    if (isinstance(e, smtplib.SMTPServerDisconnected)
                            or not isinstance(e, smtplib.SMTPException)
                            and isinstance(e, OSError)):
                        break  # the rest are tried next time
                    continue
                for row_id in ids:
                    _store.mark_notification_sent(row_id)
                sent += len(ids)
        finally:
            try:
                server.quit()
            except (OSError, smtplib.SMTPException):
                server.close()
        return {"sent": sent, "failed": failed, "errors": errors}
