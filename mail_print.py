#!/usr/bin/env python3
"""
mail_print.py – überwacht ein IMAP-Postfach und druckt Anhänge
aus Mails, die auf bestimmte Filter (Absender/Betreff) passen,
automatisch über CUPS aus.

Läuft dauerhaft (IMAP IDLE) und eignet sich als systemd-Service.
"""

import imaplib
import email
import email.header
import subprocess
import re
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
MAILBOXES = ["Telekom-Rechnungen", "Reservierungen"]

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

ATTACHMENT_DIR = Path("/tmp/mail_print_attachments")
ATTACHMENT_DIR.mkdir(exist_ok=True)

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


def print_file(path: Path):
    cmd = ["lp", "-d", CUPS_PRINTER]
    if path.suffix.lower() == ".pdf" and PDF_PAGE_RANGE:
        cmd += ["-P", PDF_PAGE_RANGE]
    cmd.append(str(path))
    log.warning("Gedruckt: %s", path.name)
    subprocess.run(cmd, check=True)


def process_message(msg_data: bytes):
    msg = email.message_from_bytes(msg_data)
    from_addr = decode_mime(msg.get("From", ""))
    subject = decode_mime(msg.get("Subject", ""))

    if not matches_filter(from_addr, subject):
        return

    log.debug("Treffer: von=%s betreff=%s", from_addr, subject)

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
        print_file(out_path)
        found_attachment = True

    if not found_attachment:
        log.debug("Keine passenden Anhänge in dieser Mail gefunden.")


# ---------------------------------------------------------------------------
# IMAP IDLE Loop
# ---------------------------------------------------------------------------

def fetch_unseen(imap: imaplib.IMAP4_SSL, mailbox: str):
    status = imap.select(mailbox)[0]
    if status != "OK":
        log.warning("Konnte Label nicht öffnen: %s", mailbox)
        return
    status, data = imap.search(None, "UNSEEN")
    if status != "OK":
        return
    for num in data[0].split():
        status, msg_data = imap.fetch(num, "(RFC822)")
        if status != "OK":
            continue
        log.debug("Verarbeite Mail aus Label: %s", mailbox)
        process_message(msg_data[0][1])
        imap.store(num, "+FLAGS", "\\Seen")


def run_once():
    """Prüft alle MAILBOXES einmal auf ungelesene Mails und beendet sich
    danach. Gedacht für den Aufruf per Cron-Job (z. B. täglich 10 Uhr)."""
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST)
        imap.login(IMAP_USER, IMAP_PASS)
        log.debug("Verbunden, prüfe ungelesene Mails in %s ...", MAILBOXES)
        for mailbox in MAILBOXES:
            fetch_unseen(imap, mailbox)
        imap.logout()
        log.debug("Durchlauf abgeschlossen.")
    except (imaplib.IMAP4.abort, OSError) as e:
        log.error("Verbindung fehlgeschlagen: %s", e)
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
        # Rohformat: b'(\\HasNoChildren) "/" "Telekom-Rechnungen"'
        decoded = f.decode()
        name = decoded.split(' "/" ')[-1].strip('"')
        print(name)
    imap.logout()


if __name__ == "__main__":
    if "--list-labels" in sys.argv:
        list_labels()
    else:
        run_once()
