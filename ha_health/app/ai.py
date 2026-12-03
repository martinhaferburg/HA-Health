"""Gesundheitsakte als Text zusammenstellen und mit Claude auswerten."""
import os
import re
from datetime import date, datetime, timedelta

import httpx

from . import db

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")

SUMMARY_TYPES = [
    ("HKQuantityTypeIdentifierBodyMass", "Gewicht", 1),
    ("HKQuantityTypeIdentifierBodyMassIndex", "BMI", 1),
    ("HKQuantityTypeIdentifierBodyFatPercentage", "Körperfett", 100),
    ("HKQuantityTypeIdentifierRestingHeartRate", "Ruhepuls", 1),
    ("HKQuantityTypeIdentifierHeartRateVariabilitySDNN", "HRV (SDNN, ms)", 1),
    ("HKQuantityTypeIdentifierOxygenSaturation", "Sauerstoffsättigung %", 100),
    ("HKQuantityTypeIdentifierRespiratoryRate", "Atemfrequenz", 1),
    ("HKQuantityTypeIdentifierVO2Max", "VO2max", 1),
]


def enabled():
    return bool(API_KEY)


def _avg(typ, days, factor):
    since = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = db.one("SELECT AVG(value) a, MIN(value) mi, MAX(value) ma, COUNT(*) n FROM vitals "
               "WHERE type=? AND start_utc>=?", (typ, since))
    if not r or not r["n"]:
        return None
    return {k: (r[k] * factor if r[k] is not None and k != "n" else r[k]) for k in r}


def vitals_summary():
    rows = []
    for typ, label, f in SUMMARY_TYPES:
        last = db.one("SELECT value, unit, start_utc FROM vitals WHERE type=? ORDER BY start_utc DESC LIMIT 1", (typ,))
        if not last:
            continue
        a30, a365 = _avg(typ, 30, f), _avg(typ, 365, f)
        rows.append({
            "label": label,
            "last": round(last["value"] * f, 1),
            "last_date": last["start_utc"][:10],
            "avg30": round(a30["a"], 1) if a30 else None,
            "avg365": round(a365["a"], 1) if a365 else None,
            "min365": round(a365["mi"], 1) if a365 else None,
            "max365": round(a365["ma"], 1) if a365 else None,
        })
    bp = db.q("SELECT start_utc, systolic, diastolic FROM blood_pressure ORDER BY start_utc DESC LIMIT 5")
    return rows, bp


def vaccination_status():
    last = {}
    for v in db.q("SELECT date, vaccine, diseases FROM vaccinations ORDER BY date"):
        for d in (v["diseases"] or v["vaccine"] or "").split(","):
            d = d.strip()
            if d:
                last[d] = (v["date"], v["vaccine"])
    return sorted(last.items())


def due_items():
    """Einfache Regeln: Tetanus/Diphtherie alle 10 Jahre, offene Aufgaben, überfällige Termine ohne Protokoll."""
    items = []
    today = date.today()
    for disease, (d, vac) in vaccination_status():
        if disease in ("Tetanus", "Diphtherie"):
            due = date.fromisoformat(d) + timedelta(days=3652)
            if due <= today + timedelta(days=180):
                items.append(f"{disease}-Auffrischung fällig ab {due:%d.%m.%Y} (zuletzt {vac}, {date.fromisoformat(d):%d.%m.%Y})")
    for t in db.q("SELECT title, due FROM tasks WHERE done=0 AND due IS NOT NULL AND due<>'' AND due<=? ORDER BY due",
                  ((today + timedelta(days=14)).isoformat(),)):
        items.append(f"Aufgabe „{t['title']}“ fällig am {t['due']}")
    for a in db.q("SELECT id, date, title FROM appointments WHERE date<? AND status<>'abgesagt' "
                  "AND (protocol IS NULL OR protocol='') ORDER BY date DESC LIMIT 5", (today.isoformat(),)):
        items.append(f"Protokoll fehlt: {a['title']} ({a['date']})")
    return items


def health_record_markdown(focus_appointment=None):
    """Kompakte Akte als Markdown – Grundlage für Briefings und den Druck-Export."""
    L = []
    profile = db.get_setting("profile", "")
    if profile:
        L += ["## Persönliche Angaben", profile, ""]
    L.append("## Diagnosen / Erkrankungen")
    dx = db.q("SELECT * FROM diagnoses ORDER BY status, since DESC")
    L += [f"- {d['name']}" + (f" ({d['icd']})" if d['icd'] else "") + f" – {d['status'] or ''}"
          + (f", seit {d['since']}" if d['since'] else "") + (f", bis {d['until']}" if d['until'] else "")
          + (f", Arzt: {d['doctor']}" if d['doctor'] else "") + (f". {d['notes']}" if d['notes'] else "")
          for d in dx] or ["- keine erfasst"]
    L += ["", "## Medikamente"]
    md = db.q("SELECT * FROM medications ORDER BY (until IS NULL OR until='') DESC, since DESC")
    L += [f"- {m['name']}" + (f" ({m['substance']})" if m['substance'] else "") + f" {m['dose'] or ''} {m['schedule'] or ''}"
          + (f", seit {m['since']}" if m['since'] else "") + (f", abgesetzt {m['until']}" if m['until'] else "")
          + (f", wegen {m['reason']}" if m['reason'] else "") for m in md] or ["- keine erfasst"]
    L += ["", "## Allergien / Unverträglichkeiten"]
    L += [f"- {a['name']}: {a['reaction'] or ''} {('(' + a['severity'] + ')') if a['severity'] else ''}"
          for a in db.q("SELECT * FROM allergies")] or ["- keine erfasst"]
    L += ["", "## Impfstatus (jeweils letzte Impfung)"]
    L += [f"- {dis}: {d} ({vac})" for dis, (d, vac) in vaccination_status()] or ["- keine erfasst"]
    rows, bp = vitals_summary()
    L += ["", "## Messwerte (letzter Wert | Ø 30 Tage | Ø 12 Monate | Spanne 12 Monate)"]
    L += [f"- {r['label']}: {r['last']} ({r['last_date']}) | {r['avg30']} | {r['avg365']} | {r['min365']}–{r['max365']}"
          for r in rows] or ["- keine"]
    if bp:
        L.append("- Blutdruck zuletzt: " + "; ".join(f"{b['systolic']:.0f}/{b['diastolic']:.0f} ({b['start_utc'][:10]})" for b in bp))
    sy = db.q("SELECT * FROM symptoms WHERE date>=? ORDER BY date DESC LIMIT 40",
              ((date.today() - timedelta(days=180)).isoformat(),))
    L += ["", "## Symptom-Tagebuch (letzte 6 Monate)"]
    L += [f"- {s['date']}: {s['symptom']}" + (f", Stärke {s['severity']}/10" if s['severity'] is not None else "")
          + (f", Dauer {s['duration']}" if s['duration'] else "") + (f" – {s['notes']}" if s['notes'] else "") for s in sy] or ["- keine Einträge"]
    pdocs = db.q("SELECT date,title,correspondent,doc_type,summary FROM documents "
                 "WHERE paperless_id IS NOT NULL ORDER BY date DESC LIMIT 25")
    if pdocs:
        L += ["", "## Dokumente (Befunde, Arztbriefe – aus Paperless)"]
        for d in pdocs:
            L.append(f"### {d['date']} – {d['title']}" + (f" ({d['doc_type']})" if d['doc_type'] else "")
                     + (f", {d['correspondent']}" if d['correspondent'] else ""))
            if d["summary"]:
                L.append(d["summary"])
    from . import labs
    lm = labs.lab_markdown()
    if lm:
        L += ["", "## Laborwerte (letzte Werte, ältere zuerst)"] + lm
    L += ["", "## Bisherige Arzttermine (neueste zuerst)"]
    for a in db.q("SELECT * FROM appointments WHERE date<=? ORDER BY date DESC LIMIT 25", (date.today().isoformat(),)):
        if focus_appointment and a["id"] == focus_appointment["id"]:
            continue
        L.append(f"### {a['date']} – {a['title'] or ''} {('(' + a['doctor'] + ')') if a['doctor'] else ''}")
        for k, lab in (("reason", "Anlass"), ("protocol", "Protokoll"), ("findings", "Befunde"), ("next_steps", "Nächste Schritte")):
            if a[k]:
                L.append(f"**{lab}:** {a[k]}")
    L += ["", "## Offene Aufgaben"]
    L += [f"- {t['title']}" + (f" (fällig {t['due']})" if t['due'] else "") for t in db.q("SELECT * FROM tasks WHERE done=0 ORDER BY due")] or ["- keine"]
    L += ["", "## Kommende Termine"]
    L += [f"- {a['date']} {a['time'] or ''} {a['title'] or ''} {a['doctor'] or ''}"
          for a in db.q("SELECT * FROM appointments WHERE date>? ORDER BY date LIMIT 10", (date.today().isoformat(),))] or ["- keine"]
    return "\n".join(L)


SYSTEM = (
    "Du bist ein sorgfältiger medizinischer Dokumentations-Assistent für einen Patienten in Deutschland. "
    "Du stellst keine Diagnosen und ersetzt keinen Arzt. Du ordnest die Akte, erkennst Zusammenhänge, Trends und Lücken, "
    "und formulierst konkrete Fragen an Ärzte. Antworte auf Deutsch in sauberem Markdown, knapp und gut gegliedert. "
    "Kennzeichne Unsicherheiten. Wenn Werte auffällig sind, nenne sie sachlich und empfiehl die ärztliche Abklärung."
)


def ask_claude(prompt, max_tokens=8000):
    if not enabled():
        raise RuntimeError("Kein ANTHROPIC_API_KEY gesetzt.")
    def _post(body):
        return httpx.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json=body, timeout=300)
    body = {"model": MODEL, "max_tokens": max_tokens, "system": SYSTEM,
            "messages": [{"role": "user", "content": prompt}], "thinking": {"type": "disabled"}}
    r = _post(body)
    if r.status_code == 400 and "thinking" in r.text:  # Modell ohne Abschalt-Option: mehr Platz statt Abschalten
        body.pop("thinking")
        body["max_tokens"] = max(max_tokens, 16000)
        r = _post(body)
    if r.status_code >= 400:
        raise RuntimeError(f"Claude-API {r.status_code}: {r.text[:300]}")
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not text:
        raise RuntimeError(f"Claude lieferte keinen Text (stop_reason={data.get('stop_reason')}, "
                           f"Blöcke={[b.get('type') for b in data.get('content', [])]})")
    return text


def appointment_text(a):
    return "\n".join(f"{lab}: {a[k]}" for k, lab in (
        ("date", "Datum"), ("time", "Uhrzeit"), ("title", "Termin"), ("doctor", "Arzt"), ("specialty", "Fachrichtung"),
        ("location", "Ort"), ("reason", "Anlass"), ("questions", "Eigene Fragen"), ("protocol", "Protokoll"),
        ("findings", "Befunde"), ("next_steps", "Nächste Schritte")) if a.get(k))


def briefing(a):
    prompt = (
        "Erstelle eine Vorbereitung für diesen Arzttermin.\n\n"
        f"# Anstehender Termin\n{appointment_text(a)}\n\n# Gesundheitsakte\n{health_record_markdown(a)}\n\n"
        "Gliederung:\n1. **Kurzüberblick** (3–5 Sätze, was der Arzt über mich wissen sollte)\n"
        "2. **Relevante Vorgeschichte für diesen Termin** (frühere Termine/Befunde bei diesem Arzt oder dieser Fachrichtung)\n"
        "3. **Aktuelle Werte & Trends** (nur relevante, mit Zahlen)\n"
        "4. **Fragen an den Arzt** (konkret, nummeriert, priorisiert)\n"
        "5. **Mitbringen** (Unterlagen, Medikamentenliste, Befunde)\n"
        "6. **Lücken in meiner Akte**, die ich vorher klären/nachtragen sollte\n"
        "Kein Fülltext."
    )
    return ask_claude(prompt)


def followup(a):
    prompt = (
        "Werte das Protokoll dieses Arzttermins aus.\n\n"
        f"# Termin\n{appointment_text(a)}\n\n# Gesundheitsakte\n{health_record_markdown(a)}\n\n"
        "Gliederung:\n1. **Zusammenfassung** in Alltagssprache\n2. **Einordnung** im Verlauf meiner Akte\n"
        "3. **Weiteres Vorgehen** – als Aufgabenliste, jede Zeile exakt im Format `- [ ] Aufgabe (fällig: JJJJ-MM-TT)`; "
        "Datum nur wenn sinnvoll ableitbar, sonst `(fällig: -)`\n4. **Offene Fragen** für den nächsten Termin\n"
        "5. **Was ich in der Akte nachtragen sollte** (Diagnosen, Medikamente)"
    )
    return ask_claude(prompt)


def overview():
    prompt = (
        "Erstelle einen Gesamtbericht zu meiner gesundheitlichen Situation, den ich ausdrucken und zu Ärzten mitnehmen kann.\n\n"
        f"# Gesundheitsakte\n{health_record_markdown()}\n\n"
        "Gliederung:\n1. **Steckbrief** (aktive Erkrankungen, Medikamente, Allergien, Impfstatus kompakt)\n"
        "2. **Verlauf der letzten 12 Monate** (Termine, Befunde, Entscheidungen)\n3. **Messwerte & Trends**\n"
        "4. **Offene Themen & empfohlenes weiteres Vorgehen** (priorisiert, mit Begründung)\n"
        "5. **Fragen, die ich mit meinen Ärzten klären sollte**\n6. **Datenlücken** in dieser Akte"
    )
    return ask_claude(prompt, max_tokens=4000)


TASK_RE = re.compile(r"^\s*[-*]\s*\[ \]\s*(.+?)\s*(?:\(fällig:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|-)\s*\))?\s*$", re.M)


def extract_tasks(text):
    return [(m.group(1).strip(), None if (m.group(2) in (None, "-")) else m.group(2)) for m in TASK_RE.finditer(text)]
