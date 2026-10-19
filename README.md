# mail-print

Überwacht ein oder mehrere Gmail-Labels per IMAP und druckt PDF/Bild-Anhänge
aus neuen Mails automatisch über CUPS aus. Gedacht für den Betrieb auf einem
Raspberry Pi (z. B. per Cron alle 5 Minuten), nicht als Dauerprozess.

## Funktionsweise

- Verbindet sich per IMAP mit Gmail (bis zu 3 Versuche im Abstand von 10 s, 30 s Timeout)
- Sucht in den in `MAILBOXES` konfigurierten Labels alle Mails ohne die Labels
  `printed` und `print_failed`
- Holt sie mit `BODY.PEEK`, der Gelesen-Status bleibt also unangetastet
- Überspringt Antworten und Weiterleitungen (`In-Reply-To`/`References`)
- Extrahiert Anhänge mit erlaubter Dateiendung (`.pdf`, `.jpg`, `.jpeg`, `.png`)
- Druckt sie über `lp` auf dem konfigurierten CUPS-Drucker aus
- Setzt nach erfolgreichem Druck das Gmail-Label `printed`

Der Druckstatus hängt bewusst an einem Label statt am Gelesen-Flag: Wird eine
Mail vorher am Handy oder im Mailprogramm geöffnet, würde sie sonst nie
gedruckt. **Nachdruck:** Label `printed` in Gmail entfernen.

Schlägt der Druck einer Mail in 3 Läufen fehl (Zähler in `failures.json`),
bekommt sie das Label `print_failed` und wird nicht mehr angefasst.

Beim ersten Start werden alle Mails gedruckt, die noch kein `printed` tragen.
Alte Mails also vorher in Gmail mit `printed` markieren.

### Benachrichtigung über FHEM (optional)

Ist `FHEM_SSH_HOST` gesetzt, meldet das Skript jeden Druck und jeden Fehler
per Telegram: Es ruft per SSH auf dem FHEM-Host
`fhem.pl 7072 'set <FHEM_DEVICE> msg …'` auf. Dafür braucht es einen
passwortlosen SSH-Key (`FHEM_SSH_KEY`) für `FHEM_SSH_USER`. Diese Meldungen
stehen nicht im FHEM-Log, sondern nur im Log des Skripts.

## Setup

### 1. Gmail vorbereiten

1. IMAP aktivieren: Gmail → Einstellungen → „Weiterleitung und POP/IMAP" → IMAP aktivieren
2. 2-Faktor-Authentifizierung aktivieren (Voraussetzung für App-Passwörter)
3. App-Passwort erstellen: https://myaccount.google.com/apppasswords
4. Gewünschte Labels anlegen bzw. vorhandene Namen ermitteln:
   ```bash
   export MAIL_PRINT_PASS="dein-app-passwort"
   python3 mail_print.py --list-labels
   ```

### 2. Konfiguration

In `mail_print.py` anpassen:

```python
IMAP_USER = "deinaccount@gmail.com"
MAILBOXES = ["invoice_telekom", "invoice_gema"]
CUPS_PRINTER = "Brother_HL-2030_series"  # Name via `lpstat -p` ermitteln
FHEM_SSH_HOST = ""                        # optional, z. B. "fhempi"
```

Läuft auch noch mit Python 3.7.

`.env.example` nach `.env` kopieren und mit echtem App-Passwort befüllen:

```bash
cp .env.example .env
chmod 600 .env
```

### 3. Manuell testen

```bash
set -a; source .env; set +a
python3 mail_print.py
```

### 4. Automatisierung per Cron

Siehe `crontab.example`. Standard: alle 5 Minuten.

```bash
crontab -e
# Inhalt aus crontab.example einfügen, Pfade anpassen
```

Log prüfen:
```bash
tail -f mail_print.log
```

## Sicherheit

- `.env` ist in `.gitignore` und wird nie eingecheckt
- Nur PDF/JPG/PNG-Anhänge werden gedruckt
- App-Passwort statt echtem Gmail-Passwort verwenden
