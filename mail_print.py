#!/usr/bin/env python3
"""
mail_print.py – überwacht ein IMAP-Postfach und druckt Anhänge
aus Mails, die auf bestimmte Filter (Absender/Betreff) passen,
automatisch über CUPS aus.

Läuft dauerhaft (IMAP IDLE) und eignet sich als systemd-Service.
"""

import imaplib
import email
import json
import email.header
import subprocess
import re
import shlex
import socket
import time
import logging
import sys
import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

IMAP_HOST = "imap.gmail.com"
IMAP_USER = "deinaccount@gmail.com"
IMAP_PASS = os.environ["MAIL_PRINT_PASS"]  # App-Passwort, siehe unten

# Ein oder mehrere Labels/Ordner, die überwacht werden sollen.
# Jede Mail in diesen Labels wird verarbeitet (kein zusätzlicher
# From/Subject-Filter nötig, da das Label selbst schon die
# Vorauswahl trifft). Exakte Namen per --list-labels ermitteln.
MAILBOXES = ["invoice_telekom", "invoice_gema"]

CUPS_PRINTER = "Brother_HL-2030_series"   # Name wie in `lpstat -p` angezeigt

# Bei PDFs nur diesen Seitenbereich drucken (None = alle Seiten).
# Betrifft nur PDFs; Bilder (jpg/png) werden immer komplett gedruckt.
PDF_PAGE_RANGE = "1"

# Optionale zusätzliche Filterregeln, falls du EIN Label breiter
# überwachst (z. B. INBOX) und dort gezielt nach Absender/Betreff
# filtern willst. Leer lassen, wenn die Labels in MAILBOXES bereits
# die passende Vorauswahl sind.
FILTERS = []

# Nur diese Dateitypen drucken (Sicherheitsnetz gegen Skripte etc.)
ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}

# FHEM-Benachrichtigung (Telegram) bei Druckvorgängen und Fehlern.
# Der Befehl wird per SSH auf dem FHEM-Host ausgeführt. Leerer
# FHEM_SSH_HOST = keine Benachrichtigung.
# Passwortloser SSH-Key-Zugang von diesem Host auf fhem@fhempi ist per
# ssh-copy-id eingerichtet (Key: ~/.ssh/id_ed25519_fhem_notify).
FHEM_SSH_USER = "fhem"
FHEM_SSH_HOST = ""  # z. B. "fhempi"
FHEM_SSH_KEY = str(Path.home() / ".ssh" / "id_ed25519_fhem_notify")
FHEM_PERL = "/usr/bin/perl"
FHEM_SCRIPT = "/opt/fhem/fhem.pl"
FHEM_PORT = "7072"
FHEM_DEVICE = "tb_TelegramBot"

# Netzwerk-Timeout für die IMAP-Verbindung (Sekunden). Python 3.7 kennt am
# IMAP4_SSL noch kein timeout-Argument, deshalb per socket.setdefaulttimeout().
IMAP_TIMEOUT = 30

# Gmail bricht die Verbindung gelegentlich von sich aus ab
# ("command: SELECT => socket error: EOF"). Beim nächsten Versuch ist das
# wieder weg, also erst nach mehreren Fehlschlägen per Telegram melden.
CONNECT_RETRIES = 3
RETRY_DELAY = 10

ATTACHMENT_DIR = Path("/tmp/mail_print_attachments")
ATTACHMENT_DIR.mkdir(exist_ok=True)

# Print state lives in Gmail labels, not in the \Seen flag: anything that
# opens a mail first (phone app, mail client) would otherwise hide it from
# us. Removing LABEL_PRINTED in Gmail makes the next run print it again.
LABEL_PRINTED = "printed"
LABEL_FAILED = "print_failed"

# After this many failed runs a mail gets LABEL_FAILED and is left alone,
# so a broken attachment does not trigger a Telegram message every 5 minutes.
MAX_ATTEMPTS = 3
FAILURE_FILE = Path(__file__).with_name("failures.json")

logging.basicConfig(
    level=logging.WARNING,  # nur Drucke + Fehler; für volle Details auf DEBUG stellen
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("mail_print")


# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------

def decode_mime(value: str) -> str:
    parts = email.header.decode_header(value)
    return "".join(
        p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else p
        for p, enc in parts
    )


def matches_filter(from_addr: str, subject: str) -> bool:
    if not FILTERS:
        return True
    for rule in FILTERS:
        if "from" in rule and not rule["from"].search(from_addr):
            continue
        if "subject" in rule and not rule["subject"].search(subject):
            continue
        return True
    return False


def fhem_notify(message: str):
    """Schickt eine Telegram-Nachricht über FHEM (FHEM_DEVICE) per SSH auf FHEM_SSH_HOST."""
    if not FHEM_SSH_HOST:
        return
    fhem_cmd = f"set {FHEM_DEVICE} msg {message}"
    remote_cmd = " ".join(
        shlex.quote(part) for part in (FHEM_PERL, FHEM_SCRIPT, FHEM_PORT, fhem_cmd)
    )
    cmd = [
        "ssh", "-i", FHEM_SSH_KEY, "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        f"{FHEM_SSH_USER}@{FHEM_SSH_HOST}", remote_cmd,
    ]
    try:
        subprocess.run(cmd, check=True, timeout=20)
    except Exception as e:
        log.error("FHEM-Benachrichtigung fehlgeschlagen: %s", e)


def close_quietly(imap: imaplib.IMAP4_SSL):
    """Schließt eine IMAP-Verbindung, ohne bei einem bereits toten Socket
    noch einen zweiten Fehler auszulösen."""
    if imap is None:
        return
    try:
        imap.logout()
    except Exception:
        pass


def load_failures() -> dict:
    try:
        return json.loads(FAILURE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_failures(failures: dict):
    FAILURE_FILE.write_text(json.dumps(failures))


def print_file(path: Path) -> bool:
    cmd = ["lp", "-d", CUPS_PRINTER]
    if path.suffix.lower() == ".pdf" and PDF_PAGE_RANGE:
        cmd += ["-P", PDF_PAGE_RANGE]
    cmd.append(str(path))
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        log.error("Druckfehler bei %s: %s", path.name, e)
        return False
    log.warning("Gedruckt: %s", path.name)
    fhem_notify(f"Gedruckt: {path.name}")
    return True


def process_message(msg_data: bytes) -> bool:
    """Prints all allowed attachments. Returns False if any of them failed;
    a mail without printable attachments counts as done."""
    msg = email.message_from_bytes(msg_data)
    from_addr = decode_mime(msg.get("From", ""))
    subject = decode_mime(msg.get("Subject", ""))

    if not matches_filter(from_addr, subject):
        return True

    # Replies and forwards land in the invoice labels too, but carry only
    # signature or quoted images. Real invoices never have these headers.
    if msg.get("In-Reply-To") or msg.get("References"):
        log.debug("Überspringe Antwort/Weiterleitung: %s", subject)
        return True

    log.debug("Treffer: von=%s betreff=%s", from_addr, subject)

    ok = True
    found_attachment = False
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        if not filename:
            continue
        filename = decode_mime(filename)
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            log.debug("Überspringe Anhang mit unerlaubter Endung: %s", filename)
            continue

        out_path = ATTACHMENT_DIR / filename
        out_path.write_bytes(part.get_payload(decode=True))
        if not print_file(out_path):
            ok = False
        found_attachment = True

    if not found_attachment:
        log.debug("Keine passenden Anhänge in dieser Mail gefunden.")
    return ok


# ---------------------------------------------------------------------------
# IMAP IDLE Loop
# ---------------------------------------------------------------------------

def fetch_pending(imap: imaplib.IMAP4_SSL, mailbox: str):
    # Read-write select is needed to store labels; BODY.PEEK keeps \Seen
    # untouched, so unread invoices stay unread for the user.
    status = imap.select(mailbox)[0]
    if status != "OK":
        log.warning("Konnte Label nicht öffnen: %s", mailbox)
        return
    query = f"-label:{LABEL_PRINTED} -label:{LABEL_FAILED}"
    status, data = imap.uid("SEARCH", "X-GM-RAW", f'"{query}"')
    if status != "OK":
        log.warning("Suche in %s fehlgeschlagen: %s", mailbox, data)
        return
    for uid in data[0].split():
        status, msg_data = imap.uid("FETCH", uid, "(X-GM-MSGID BODY.PEEK[])")
        if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
            continue
        match = re.search(rb"X-GM-MSGID (\d+)", msg_data[0][0])
        msgid = match.group(1).decode() if match else uid.decode()
        log.debug("Verarbeite Mail aus Label: %s", mailbox)

        failures = load_failures()
        if process_message(msg_data[0][1]):
            imap.uid("STORE", uid, "+X-GM-LABELS", f"({LABEL_PRINTED})")
            if failures.pop(msgid, None) is not None:
                save_failures(failures)
            continue

        attempts = failures.get(msgid, 0) + 1
        if attempts < MAX_ATTEMPTS:
            failures[msgid] = attempts
            save_failures(failures)
            continue
        failures.pop(msgid, None)
        save_failures(failures)
        imap.uid("STORE", uid, "+X-GM-LABELS", f"({LABEL_FAILED})")
        subject = decode_mime(email.message_from_bytes(msg_data[0][1]).get("Subject", ""))
        log.error("Nach %d Versuchen aufgegeben: %s", attempts, subject)
        fhem_notify(
            f"Fehler: Mail \"{subject}\" nach {attempts} Versuchen nicht gedruckt, "
            f"Label {LABEL_FAILED} gesetzt"
        )


def run_once():
    """Checks all MAILBOXES once for mails without LABEL_PRINTED and exits.
    Meant to be run from cron.

    A single failure is usually a hiccup on Gmail's side, so the connection
    is retried up to CONNECT_RETRIES times before reporting it. Mails already
    handled carry LABEL_PRINTED by then and are not printed again."""
    last_error = None

    for attempt in range(1, CONNECT_RETRIES + 1):
        imap = None
        try:
            imap = imaplib.IMAP4_SSL(IMAP_HOST)
            imap.login(IMAP_USER, IMAP_PASS)
            log.debug("Verbunden, prüfe offene Mails in %s ...", MAILBOXES)
            for mailbox in MAILBOXES:
                fetch_pending(imap, mailbox)
            imap.logout()
            log.debug("Durchlauf abgeschlossen.")
            return
        except (imaplib.IMAP4.abort, OSError) as e:
            last_error = e
            log.debug("Versuch %d/%d fehlgeschlagen: %s", attempt, CONNECT_RETRIES, e)
            close_quietly(imap)
            if attempt < CONNECT_RETRIES:
                time.sleep(RETRY_DELAY)

    log.error("Verbindung fehlgeschlagen (%d Versuche): %s", CONNECT_RETRIES, last_error)
    fhem_notify(
        f"Fehler: Verbindung zu {IMAP_HOST} nach {CONNECT_RETRIES} Versuchen "
        f"fehlgeschlagen ({last_error})"
    )
    sys.exit(1)


def list_labels():
    """Zeigt alle IMAP-Ordner/Labels mit dem exakten Namen, der für
    MAILBOX eingetragen werden muss."""
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    imap.login(IMAP_USER, IMAP_PASS)
    status, folders = imap.list()
    if status != "OK":
        print("Fehler beim Abrufen der Ordner.")
        return
    for f in folders:
        # Rohformat: b'(\\HasNoChildren) "/" "invoice_telekom"'
        decoded = f.decode()
        name = decoded.split(' "/" ')[-1].strip('"')
        print(name)
    imap.logout()


if __name__ == "__main__":
    socket.setdefaulttimeout(IMAP_TIMEOUT)
    try:
        if "--list-labels" in sys.argv:
            list_labels()
        else:
            run_once()
    except SystemExit:
        raise
    except Exception as e:
        log.error("Unerwarteter Fehler: %s", e)
        fhem_notify(f"Fehler: {e}")
        sys.exit(1)
