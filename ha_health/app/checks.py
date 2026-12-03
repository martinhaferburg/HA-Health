"""Automatische Checks, Push-Benachrichtigungen und Kalender-Export."""
import logging
import os
import secrets
from datetime import date, datetime, timedelta

import httpx

from . import ai, db, ha

log = logging.getLogger("checks")
APP_URL = "https://ha-health.hound-degree.ts.net"


# ------------------------------------------------------------------ Benachrichtigungen
def notify_target():
    return db.get_setting("notify_target", "mobile_app_iphone")


def notify(title, message, path="/"):
    """Push aufs iPhone über die Home-Assistant-Companion-App."""
    if not ha.enabled() or db.get_setting("notify_enabled", "1") != "1":
        return False
    try:
        r = httpx.post(f"{ha.HA_URL}/api/services/notify/{notify_target()}", timeout=15,
                       headers={"Authorization": f"Bearer {ha.HA_TOKEN}"},
                       json={"title": title, "message": message[:240],
                             "data": {"url": "hahealth://open?path=" + path, "clickAction": "hahealth://open?path=" + path, "group": "ha-health"}})
        r.raise_for_status()
        db.exe("INSERT INTO notifications(title,message,path) VALUES (?,?,?)", (title, message, path))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Benachrichtigung fehlgeschlagen: %s", e)
        return False


def migrate():
    with db.connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP, title TEXT, message TEXT, path TEXT);
        CREATE TABLE IF NOT EXISTS chat (
            id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP, role TEXT, content TEXT, actions TEXT);
        """)


# ------------------------------------------------------------------ Claude-Auswertungen
def lab_review():
    from . import labs
    lm = labs.lab_markdown()
    if not lm:
        raise RuntimeError("Noch keine bestätigten Laborwerte vorhanden.")
    prompt = (
        "Werte meine Laborwerte aus. Schwerpunkte: Schilddrüse, Harnsäure/Niere, Psoriasis/Entzündung, Stoffwechsel.\n\n"
        f"# Gesundheitsakte\n{ai.health_record_markdown()}\n\n"
        "Gliederung:\n1. **Auf einen Blick** (Ampel je Bereich: grün/gelb/rot mit einem Satz)\n"
        "2. **Auffällige Werte** mit Zahl, Referenz und Trend (steigend/fallend/stabil seit wann)\n"
        "3. **Zusammenhänge** (z. B. Medikamente ↔ Werte, Schilddrüse ↔ Gewicht/Puls, Harnsäure ↔ Niere/Ernährung, "
        "Psoriasis-Therapie ↔ Leber/Blutbild)\n"
        "4. **Fehlende oder überfällige Kontrollen** (welcher Wert, wie lange her, üblicher Abstand)\n"
        "5. **Fragen an den Arzt** (nummeriert)\n"
        "Keine Diagnosen stellen, keine Therapieänderungen empfehlen – nur einordnen und Fragen formulieren."
    )
    return ai.ask_claude(prompt, max_tokens=8000)


def monthly_check():
    prompt = (
        f"Monatlicher Gesundheits-Check zum {date.today():%d.%m.%Y}.\n\n# Gesundheitsakte\n{ai.health_record_markdown()}\n\n"
        "Gliederung:\n1. **Was sich im letzten Monat verändert hat** (Werte, Termine, Befunde, Symptome)\n"
        "2. **Trends** bei Gewicht, Ruhepuls, HRV, Blutdruck, Schlaf und Laborwerten (mit Zahlen)\n"
        "3. **Offene Punkte**: Aufgaben, fehlende Protokolle, überfällige Kontrollen, Impf-Auffrischungen\n"
        "4. **Die nächsten 4 Wochen**: anstehende Termine und was dafür vorzubereiten ist\n"
        "5. **Drei konkrete Vorschläge** für diesen Monat\n"
        "Knapp, ehrlich, keine Floskeln."
    )
    return ai.ask_claude(prompt, max_tokens=8000)


def pre_visit_check(a):
    prompt = (
        "Morgen ist dieser Arzttermin. Erstelle einen kurzen Spickzettel für das Gespräch (max. 1 Bildschirmseite).\n\n"
        f"# Termin\n{ai.appointment_text(a)}\n\n# Gesundheitsakte\n{ai.health_record_markdown(a)}\n\n"
        "Gliederung: **Worum es geht** (2 Sätze) · **Neue Werte/Befunde seit dem letzten Besuch** · "
        "**Meine 3–5 wichtigsten Fragen** · **Mitbringen**"
    )
    return ai.ask_claude(prompt, max_tokens=6000)


def _err(msg):
    """Fehler sichtbar machen (Übersicht zeigt den letzten Fehler)."""
    log.warning(msg)
    db.set_setting("last_error", f"{datetime.now():%d.%m. %H:%M} – {msg}"[:300])


def weekly_check():
    prompt = (f"Wochenbericht zum {date.today():%d.%m.%Y}.\n\n# Gesundheitsakte\n{ai.health_record_markdown()}\n\n"
              "Fasse die letzten 7 Tage knapp zusammen: Schlaf, Ruhepuls, HRV, Aktivität, Gewicht, Symptome, "
              "Termine/Aufgaben der nächsten Woche. Max. 12 Zeilen, ehrlich, mit Zahlen. Ende: 1 konkrete Empfehlung.")
    return ai.ask_claude(prompt, max_tokens=4000)


def _save_report(kind, title, text, aid=None):
    return db.exe("INSERT INTO reports(kind,title,content,appointment_id) VALUES (?,?,?,?)", (kind, title, text, aid))


# ------------------------------------------------------------------ Zeitplan
def run_due_checks():
    if not ai.enabled():
        return
    today = date.today()
    # 1) Monatscheck am 1.
    month = today.strftime("%Y-%m")
    if today.day == 1 and db.get_setting("monthly_done", "") != month:
        try:
            rid = _save_report("Monatscheck", f"Gesundheits-Check {today:%m/%Y}", monthly_check())
            db.set_setting("monthly_done", month)
            notify("Monatlicher Gesundheits-Check", "Dein Check für diesen Monat ist fertig.", f"/berichte/{rid}")
        except Exception as e:  # noqa: BLE001
            _err(f"Monatscheck fehlgeschlagen: {e}")
    # 1b) Wochenbericht sonntags
    week = today.strftime("%G-%V")
    if today.weekday() == 6 and db.get_setting("weekly_done", "") != week:
        try:
            rid = _save_report("Wochenbericht", f"Wochenbericht KW {today:%V}", weekly_check())
            db.set_setting("weekly_done", week)
            notify("Wochenbericht", "Deine Woche im Überblick ist fertig.", f"/berichte/{rid}")
        except Exception as e:  # noqa: BLE001
            _err(f"Wochenbericht fehlgeschlagen: {e}")
    # 2) Termine: 7 Tage vorher Vorbereitung, 1 Tag vorher Spickzettel
    for a in db.q("SELECT * FROM appointments WHERE status='geplant' AND date BETWEEN ? AND ?",
                  ((today + timedelta(days=1)).isoformat(), (today + timedelta(days=7)).isoformat())):
        days = (date.fromisoformat(a["date"]) - today).days
        try:
            if 2 <= days <= 7 and not a["briefing"] and db.get_setting(f"pre7_{a['id']}", "") != "1":
                db.set_setting(f"pre7_{a['id']}", "1")
                text = ai.briefing(a)
                db.exe("UPDATE appointments SET briefing=? WHERE id=?", (text, a["id"]))
                _save_report("Vorbereitung", f"Vorbereitung: {a['title']} ({a['date']})", text, a["id"])
                notify(f"Termin in {days} Tagen", f"{a['title']} am {a['date'][8:10]}.{a['date'][5:7]}. – Vorbereitung ist fertig.",
                       f"/termine/{a['id']}")
            if days == 1 and db.get_setting(f"pre1_{a['id']}", "") != "1":
                db.set_setting(f"pre1_{a['id']}", "1")
                rid = _save_report("Spickzettel", f"Morgen: {a['title']}", pre_visit_check(a), a["id"])
                notify("Morgen Arzttermin", f"{a['title']} {a['time'] or ''} – dein Spickzettel liegt bereit.", f"/berichte/{rid}")
        except Exception as e:  # noqa: BLE001
            _err(f"Termin-Check {a['id']} fehlgeschlagen: {e}")


# ------------------------------------------------------------------ Kalender (ICS)
def ics_token():
    t = db.get_setting("ics_token", "")
    if not t:
        t = secrets.token_urlsafe(24)
        db.set_setting("ics_token", t)
    return t


def _esc(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _vevent(a):
    d = a["date"].replace("-", "")
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    if a.get("time"):
        t = a["time"].replace(":", "")[:4] + "00"
        h, m = int(a["time"][:2]), int(a["time"][3:5])
        end = (datetime(2000, 1, 1, h, m) + timedelta(hours=1)).strftime("%H%M%S")
        when = f"DTSTART;TZID=Europe/Berlin:{d}T{t}\r\nDTEND;TZID=Europe/Berlin:{d}T{end}"
    else:
        nxt = (date.fromisoformat(a["date"]) + timedelta(days=1)).strftime("%Y%m%d")
        when = f"DTSTART;VALUE=DATE:{d}\r\nDTEND;VALUE=DATE:{nxt}"
    desc = "\n".join(x for x in (a.get("reason"), a.get("doctor"), f"{APP_URL}/termine/{a['id']}") if x)
    return ("BEGIN:VEVENT\r\n"
            f"UID:ha-health-{a['id']}@ha-health\r\nDTSTAMP:{stamp}\r\n{when}\r\n"
            f"SUMMARY:{_esc(a.get('title') or 'Arzttermin')}\r\n"
            f"LOCATION:{_esc(a.get('location'))}\r\nDESCRIPTION:{_esc(desc)}\r\n"
            "BEGIN:VALARM\r\nTRIGGER:-P1D\r\nACTION:DISPLAY\r\nDESCRIPTION:Arzttermin morgen\r\nEND:VALARM\r\n"
            "END:VEVENT\r\n")


def ics(appointments):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//HA Health//DE\r\nCALSCALE:GREGORIAN\r\n"
            "X-WR-CALNAME:HA Health\r\n" + "".join(_vevent(a) for a in appointments) + "END:VCALENDAR\r\n")
