"""Ärzte aus vorhandenen Daten erkennen und die Akte auf Auffälligkeiten prüfen."""
import re
from datetime import date

from . import db

# Namen, die Martin schon in Befunden/Terminen genannt hat (ohne erfundene Details)
try:  # persönliche Startdaten liegen nur lokal (seed_private.py, nicht im Repo)
    from .seed_private import ALIASES, DETAILS, DOCTOLIB
except ImportError:
    DETAILS, DOCTOLIB, ALIASES = {}, [], {}
SEED = list(DETAILS)


def import_doctolib():
    n = 0
    for d, t, title, doc, sp in DOCTOLIB:
        if db.one("SELECT id FROM appointments WHERE date=? AND time=?", (d, t)):
            continue
        db.exe("INSERT OR IGNORE INTO appointments(date,time,title,doctor,specialty,status,calendar_uid) VALUES (?,?,?,?,?,?,?)",
               (d, t, title, doc, sp, "erledigt", f"doctolib-{d}-{t}"))
        n += 1
    return n


def canon(name):
    return ALIASES.get(key(name), name)


SEED = list(DETAILS)
SOURCES = [("appointments", "doctor", None), ("diagnoses", "doctor", None), ("medications", "doctor", None),
           ("vaccinations", "doctor", "date>='2015-01-01'"), ("documents", "correspondent", None)]
TITLES = re.compile(r"\b(dr|med|dipl|prof|dres|praxis|hausarztpraxis|gemeinschaftspraxis|herr|frau)\b\.?", re.I)


def key(name):
    n = TITLES.sub(" ", (name or "").lower())
    return re.sub(r"[^a-zäöüß ]", " ", n).split() and " ".join(re.sub(r"[^a-zäöüß ]", " ", n).split())


def _same(a, b):
    ka, kb = key(a), key(b)
    return bool(ka and kb and (ka == kb or ka in kb.split() or kb in ka.split() or ka in kb or kb in ka))


def scan():
    """Legt fehlende Ärzte an. Gibt (angelegt, vorhandene) zurück."""
    for d in db.q("SELECT id, name FROM doctors"):
        if canon(d["name"]) != d["name"]:
            db.exe("UPDATE doctors SET name=? WHERE id=?", (canon(d["name"]), d["id"]))
    existing = [d["name"] for d in db.q("SELECT name FROM doctors")]
    found = {}
    for n in SEED:
        found.setdefault(key(n), {"name": n, "n": 0})
    for tbl, col, where in SOURCES:
        sql = f"SELECT {col} name, COUNT(*) n FROM {tbl} WHERE {col} IS NOT NULL AND {col}<>''" + (f" AND {where}" if where else "") + f" GROUP BY {col}"
        for r in db.q(sql):
            r = {"name": canon(r["name"]), "n": r["n"]}
            k = key(r["name"])
            if not k or len(k) < 3:
                continue
            e = found.setdefault(k, {"name": r["name"].strip(), "n": 0})
            if len(r["name"]) > len(e["name"]) and _same(e["name"], r["name"]):
                e["name"] = r["name"].strip()
            e["n"] += r["n"]
    created = []
    for e in found.values():
        if any(_same(e["name"], x) for x in existing):
            continue
        sp = db.one("SELECT specialty, COUNT(*) c FROM appointments WHERE doctor LIKE ? AND specialty<>'' GROUP BY specialty ORDER BY c DESC LIMIT 1",
                    (f"%{key(e['name']).split()[-1]}%",))
        pr = db.one("SELECT practice FROM vaccinations WHERE doctor=? AND practice<>'' ORDER BY date DESC LIMIT 1", (e["name"],))
        db.exe("INSERT INTO doctors(name,specialty,practice,keywords,notes) VALUES (?,?,?,?,?)",
               (e["name"], sp["specialty"] if sp else None, pr["practice"] if pr else None, key(e["name"]),
                f"automatisch aus Daten erkannt ({e['n']} Einträge)" if e["n"] else "aus Befunden übernommen – bitte ergänzen"))
        existing.append(e["name"])
        created.append(e["name"])
    # recherchierte Details nur in LEERE Felder schreiben, nie Eigenes überschreiben
    for d in db.q("SELECT * FROM doctors"):
        for name, det in DETAILS.items():
            if not _same(d["name"], name):
                continue
            for k, v in det.items():
                if not d[k] or (k == "notes" and ("automatisch" in (d[k] or "") or (d[k] or "").startswith("aus Befunden"))):
                    db.exe(f"UPDATE doctors SET {k}=? WHERE id=?", (v, d["id"]))
            if len(key(d["name"]).split()) == 1 and len(key(name).split()) > 1:
                db.exe("UPDATE doctors SET name=? WHERE id=?", (name, d["id"]))
    return created, len(existing) - len(created)


def audit():
    out = []
    docs = db.q("SELECT * FROM doctors ORDER BY name")
    names = [d["name"] for d in docs]
    for d in docs:
        miss = [l for k, l in (("specialty", "Fachrichtung"), ("practice", "Praxis"), ("phone", "Telefon"), ("address", "Adresse")) if not d[k]]
        if miss:
            out.append(("warn", f"{d['name']}: fehlt {', '.join(miss)}", f"/akte/aerzte/{d['id']}"))
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if _same(a, b):
                out.append(("warn", f"Mögliches Duplikat: „{a}“ und „{b}“", "/akte/aerzte"))
    for tbl, col, where in SOURCES[:3] + SOURCES[4:]:
        for r in db.q(f"SELECT DISTINCT {col} n FROM {tbl} WHERE {col} IS NOT NULL AND {col}<>''"):
            if not any(_same(canon(r["n"]), x) for x in names):
                out.append(("info", f"„{r['n']}“ ({tbl}) hat keinen Arzt-Eintrag", "/akte/aerzte"))
    today = date.today().isoformat()
    for a in db.q("SELECT id,date,title FROM appointments WHERE status='geplant' AND date<? ORDER BY date", (today,)):
        out.append(("warn", f"Termin „{a['title']}“ am {a['date'][8:10]}.{a['date'][5:7]}.{a['date'][:4]} liegt zurück, ist aber noch „geplant“", f"/termine/{a['id']}"))
    for a in db.q("SELECT id,date,title FROM appointments WHERE (doctor IS NULL OR doctor='') ORDER BY date DESC LIMIT 10"):
        out.append(("info", f"Termin „{a['title']}“ ({a['date']}) ohne Arzt", f"/termine/{a['id']}"))
    for v in db.q("SELECT id,date,vaccine FROM vaccinations WHERE date>?", (today,)):
        out.append(("bad", f"Impfung „{v['vaccine']}“ liegt in der Zukunft ({v['date']})", f"/akte/impfungen/{v['id']}"))
    for d in db.q("SELECT id,title FROM documents WHERE content IS NULL OR content=''"):
        out.append(("info", f"Dokument „{d['title']}“ ohne erkannten Text (Paperless-OCR prüfen)", "/dokumente"))
    return out
