"""Gesundheitsberater: Chat mit Claude, der Gesagtes direkt in die Akte einsortiert."""
import json
import re
from datetime import date, timedelta

from . import ai, db, labs

INSTRUCTIONS = """Du bist mein persönlicher Gesundheitsberater mit Zugriff auf meine komplette Akte (unten).
Ich erzähle dir frei (oft diktiert, daher mit Tippfehlern), z. B. was beim Arzt war, wie es mir geht,
neue Termine, Medikamentenänderungen oder Fragen.

Deine Antwort hat zwei Teile:
1. Eine kurze, hilfreiche Antwort auf Deutsch (Markdown): einordnen, Zusammenhänge zur Akte herstellen,
   bei Bedarf nachfragen. Keine Diagnosen, keine Therapieänderungen – bei Warnzeichen klar zur ärztlichen
   Abklärung bzw. 112/116117 raten.
2. Ganz am Ende GENAU EINEN Codeblock ```json mit den Einträgen, die in die Akte gehören:
{"aktionen": [
  {"typ": "protokoll", "termin_id": <ID aus der Terminliste oder null>, "datum": "JJJJ-MM-TT", "titel": "...",
   "arzt": "...", "protokoll": "was besprochen wurde", "befunde": "...", "naechste_schritte": "..."},
  {"typ": "symptom", "datum": "JJJJ-MM-TT", "symptom": "...", "staerke": 0-10|null, "dauer": "...", "notiz": "..."},
  {"typ": "aufgabe", "titel": "...", "faellig": "JJJJ-MM-TT"|null},
  {"typ": "termin", "datum": "JJJJ-MM-TT", "uhrzeit": "HH:MM"|null, "titel": "...", "arzt": "...", "ort": "...", "anlass": "..."},
  {"typ": "medikament", "name": "...", "wirkstoff": "...", "dosis": "...", "einnahme": "...", "grund": "...", "abgesetzt": false},
  {"typ": "diagnose", "name": "...", "icd": "...", "status": "aktiv|Verdacht|chronisch|abgeheilt"},
  {"typ": "laborwert", "datum": "JJJJ-MM-TT", "name": "...", "wert": "...", "einheit": "...", "ref_unten": null, "ref_oben": null}
]}
Nur Einträge, die sich klar aus meiner Nachricht ergeben. Relative Angaben („heute“, „nächsten Dienstag“)
in echte Daten umrechnen. Wenn nichts einzutragen ist: {"aktionen": []}.
"""


def _appointment_list():
    rows = db.q("SELECT id,date,time,title,doctor FROM appointments WHERE date BETWEEN ? AND ? ORDER BY date",
                ((date.today() - timedelta(days=90)).isoformat(), (date.today() + timedelta(days=180)).isoformat()))
    return "\n".join(f"- ID {r['id']}: {r['date']} {r['time'] or ''} {r['title'] or ''} {r['doctor'] or ''}" for r in rows) or "- keine"


def history(limit=30):
    rows = db.q("SELECT * FROM chat ORDER BY id DESC LIMIT ?", (limit,))[::-1]
    for r in rows:
        r["actions_list"] = json.loads(r["actions"]) if r.get("actions") else []
    return rows


def ask(message):
    db.exe("INSERT INTO chat(role,content) VALUES ('user',?)", (message,))
    past = db.q("SELECT role,content FROM chat ORDER BY id DESC LIMIT 12")[::-1][:-1]
    convo = "\n\n".join(f"{'Ich' if p['role'] == 'user' else 'Berater'}: {p['content']}" for p in past)
    weekday = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"][date.today().weekday()]
    prompt = (f"{INSTRUCTIONS}\nHeute ist {weekday}, {date.today().isoformat()}.\n\n"
              f"# Termine (für termin_id)\n{_appointment_list()}\n\n# Gesundheitsakte\n{ai.health_record_markdown()}\n\n"
              + (f"# Bisheriges Gespräch\n{convo}\n\n" if convo else "") + f"# Meine neue Nachricht\n{message}")
    raw = ai.ask_claude(prompt, max_tokens=3000)
    m = re.search(r"```json\s*(\{.*?\})\s*```", raw, re.S)
    actions = []
    if m:
        try:
            actions = json.loads(m.group(1)).get("aktionen") or []
        except json.JSONDecodeError:
            actions = []
        raw = (raw[:m.start()] + raw[m.end():]).strip()
    done = [apply(a, source="Berater") for a in actions]
    done = [d for d in done if d]
    db.exe("INSERT INTO chat(role,content,actions) VALUES ('assistant',?,?)", (raw, json.dumps(done, ensure_ascii=False)))
    return raw, done


def _new_appointment(a, source):
    uid = f"hah-{a.get('datum')}-{(a.get('titel') or '')[:40]}"
    if db.one("SELECT id FROM appointments WHERE calendar_uid=?", (uid,)):
        return None
    aid = db.exe("INSERT INTO appointments(date,time,title,doctor,location,reason,status,calendar_uid) VALUES (?,?,?,?,?,?,?,?)",
                 (a.get("datum"), a.get("uhrzeit") or "", a.get("titel") or "Arzttermin", a.get("arzt"), a.get("ort"),
                  a.get("anlass"), "geplant" if (a.get("datum") or "") >= date.today().isoformat() else "erledigt", uid))
    return aid


def apply(a, source="Berater", document_id=None):
    """Führt eine Aktion aus. Unkritisches direkt, Medizinisches (Diagnose/Medikament/Labor) als Vorschlag."""
    t = a.get("typ")
    try:
        if t == "protokoll":
            aid = a.get("termin_id")
            if not aid or not db.one("SELECT id FROM appointments WHERE id=?", (aid,)):
                aid = _new_appointment({"datum": a.get("datum") or date.today().isoformat(), "titel": a.get("titel"),
                                        "arzt": a.get("arzt")}, source)
                if not aid:
                    return None
            cur = db.one("SELECT * FROM appointments WHERE id=?", (aid,))

            def join(old, new):
                return (f"{old}\n\n{new}" if old else new) if new else old
            db.exe("UPDATE appointments SET protocol=?, findings=?, next_steps=?, doctor=COALESCE(NULLIF(doctor,''),?), "
                   "status=CASE WHEN date<=? THEN 'erledigt' ELSE status END WHERE id=?",
                   (join(cur["protocol"], a.get("protokoll")), join(cur["findings"], a.get("befunde")),
                    join(cur["next_steps"], a.get("naechste_schritte")), a.get("arzt"), date.today().isoformat(), aid))
            return {"text": f"Protokoll zu „{cur['title']}“ ({cur['date']}) gespeichert", "link": f"/termine/{aid}"}
        if t == "symptom":
            db.exe("INSERT INTO symptoms(date,symptom,severity,duration,notes) VALUES (?,?,?,?,?)",
                   (a.get("datum") or date.today().isoformat(), a.get("symptom"), a.get("staerke"), a.get("dauer"), a.get("notiz")))
            return {"text": f"Tagebuch: {a.get('symptom')}", "link": "/akte/tagebuch"}
        if t == "aufgabe":
            db.exe("INSERT INTO tasks(title,due,notes) VALUES (?,?,?)", (a.get("titel"), a.get("faellig"), source))
            return {"text": f"Aufgabe: {a.get('titel')}", "link": "/"}
        if t == "termin":
            aid = _new_appointment(a, source)
            if not aid:
                return {"text": f"Termin {a.get('datum')} {a.get('titel')} war schon eingetragen", "link": "/termine"}
            return {"text": f"Termin {a.get('datum')} {a.get('uhrzeit') or ''} {a.get('titel')} angelegt",
                    "link": f"/termine/{aid}", "ics": f"/termine/{aid}/kalender.ics"}
        if t in ("medikament", "diagnose"):
            kind = "medikament" if t == "medikament" else "diagnose"
            payload = dict(a, since=a.get("datum") or date.today().isoformat())
            db.exe("INSERT INTO suggestions(kind,payload,document_id) VALUES (?,?,?)",
                   (kind, json.dumps(payload, ensure_ascii=False), document_id))
            return {"text": f"{'Medikament' if kind == 'medikament' else 'Diagnose'} „{a.get('name')}“ zur Prüfung vorgemerkt",
                    "link": "/labor#vorschlaege"}
        if t == "laborwert":
            labs.add(a.get("datum") or date.today().isoformat(), a.get("name"), a.get("wert"), a.get("einheit"),
                     a.get("ref_unten"), a.get("ref_oben"), status="vorschlag", document_id=document_id, source=source)
            return {"text": f"Laborwert {a.get('name')} {a.get('wert')} zur Prüfung vorgemerkt", "link": "/labor#vorschlaege"}
    except Exception as e:  # noqa: BLE001
        return {"text": f"Konnte „{t}“ nicht eintragen: {e}", "link": ""}
    return None
