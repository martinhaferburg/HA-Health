"""Laborwerte: Themen-Gruppen, Normalisierung, Auswertung von Befunden, Vorschläge zum Bestätigen."""
import json
import re

from . import ai, db

# Themen → Parameter: (Schlüssel, Anzeigename, Standardeinheit, Ref. unten, Ref. oben, Aliase)
PANELS = {
    "schilddruese": ("Schilddrüse", [
        ("tsh", "TSH", "mU/l", 0.4, 4.0, ["tsh basal", "tsh-basal", "thyreotropin"]),
        ("ft4", "fT4", "ng/dl", 0.93, 1.7, ["freies t4", "ft4", "f-t4", "freies thyroxin"]),
        ("ft3", "fT3", "pg/ml", 2.0, 4.4, ["freies t3", "ft3", "f-t3", "freies trijodthyronin"]),
        ("tpo_ak", "TPO-AK", "IU/ml", None, 34, ["anti-tpo", "tpo-ak", "tpo ak", "mak", "anti-tpo-ak"]),
        ("trak", "TRAK", "IU/l", None, 1.75, ["trak", "trak human", "tsh-rezeptor-ak"]),
        ("tg_ak", "Tg-AK", "IU/ml", None, 115, ["anti-tg", "tak", "tg-ak", "thyreoglobulin-ak"]),
        ("thyreoglobulin", "Thyreoglobulin", "ng/ml", None, None, ["tg", "thyreoglobulin"]),
        ("calcitonin", "Calcitonin", "pg/ml", None, 11.8, ["calcitonin"]),
        ("schilddruese_volumen", "Schilddrüsenvolumen", "ml", None, 25, ["volumen", "gesamtvolumen"]),
    ]),
    "harnsaeure": ("Harnsäure & Niere", [
        ("harnsaeure", "Harnsäure", "mg/dl", 3.4, 7.0, ["harnsäure", "urat", "uric acid"]),
        ("kreatinin", "Kreatinin", "mg/dl", 0.7, 1.2, ["kreatinin", "creatinin"]),
        ("egfr", "eGFR", "ml/min/1,73m²", 90, None, ["egfr", "gfr", "ckd-epi"]),
        ("harnstoff", "Harnstoff", "mg/dl", 17, 43, ["harnstoff", "urea"]),
        ("kalium", "Kalium", "mmol/l", 3.5, 5.1, ["kalium", "k+"]),
    ]),
    "psoriasis": ("Psoriasis & Entzündung", [
        ("crp", "CRP", "mg/l", None, 5.0, ["crp", "c-reaktives protein"]),
        ("bsg", "BSG", "mm/h", None, 15, ["bsg", "blutsenkung"]),
        ("leukozyten", "Leukozyten", "/nl", 3.9, 10.2, ["leukozyten", "leukos", "wbc"]),
        ("haemoglobin", "Hämoglobin", "g/dl", 13.5, 17.2, ["hämoglobin", "hb", "haemoglobin"]),
        ("thrombozyten", "Thrombozyten", "/nl", 150, 370, ["thrombozyten", "thrombos", "plt"]),
        ("got", "GOT (AST)", "U/l", None, 50, ["got", "ast", "asat"]),
        ("gpt", "GPT (ALT)", "U/l", None, 50, ["gpt", "alt", "alat"]),
        ("ggt", "Gamma-GT", "U/l", None, 60, ["gamma-gt", "ggt", "γ-gt", "y-gt"]),
        ("pasi", "PASI (Hautbefall)", "Punkte", None, None, ["pasi"]),
    ]),
    "stoffwechsel": ("Stoffwechsel & Vitamine", [
        ("vitamin_d", "Vitamin D (25-OH)", "ng/ml", 30, 100, ["vitamin d", "25-oh-vitamin d", "25-oh-d", "calcidiol", "vit. d"]),
        ("hba1c", "HbA1c", "%", None, 5.7, ["hba1c"]),
        ("glukose", "Glukose nüchtern", "mg/dl", 70, 100, ["glukose", "glucose", "blutzucker"]),
        ("cholesterin", "Cholesterin gesamt", "mg/dl", None, 200, ["cholesterin", "gesamtcholesterin"]),
        ("ldl", "LDL", "mg/dl", None, 116, ["ldl", "ldl-cholesterin"]),
        ("hdl", "HDL", "mg/dl", 40, None, ["hdl", "hdl-cholesterin"]),
        ("triglyceride", "Triglyceride", "mg/dl", None, 150, ["triglyceride", "triglyzeride"]),
        ("calcium", "Calcium", "mmol/l", 2.2, 2.65, ["calcium", "kalzium"]),
        ("parathormon", "Parathormon", "pg/ml", 15, 65, ["pth", "parathormon"]),
    ]),
}
PARAMS = {k: (panel, name, unit, lo, hi) for panel, (_, ps) in PANELS.items() for k, name, unit, lo, hi, _a in ps}
_ALIASES = {}
for _panel, (_t, _ps) in PANELS.items():
    for _k, _n, _u, _lo, _hi, _al in _ps:
        for a in [_k, _n] + _al:
            _ALIASES[re.sub(r"[\s_.()-]", "", a.lower())] = _k

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_results (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    param TEXT NOT NULL,
    name TEXT,
    value REAL,
    value_text TEXT,
    unit TEXT,
    ref_low REAL,
    ref_high REAL,
    status TEXT DEFAULT 'ok',
    document_id INTEGER,
    source TEXT,
    note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_lab_uni ON lab_results(date, param, value_text);
CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    document_id INTEGER,
    status TEXT DEFAULT 'offen',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


def migrate():
    with db.connect() as con:
        con.executescript(SCHEMA)
        cols = {r["name"] for r in con.execute("PRAGMA table_info(documents)")}
        if "extracted" not in cols:
            con.execute("ALTER TABLE documents ADD COLUMN extracted INTEGER DEFAULT 0")


def normalize(name):
    key = re.sub(r"[\s_.()-]", "", (name or "").lower())
    if key in _ALIASES:
        return _ALIASES[key]
    for a, k in _ALIASES.items():
        if len(a) >= 4 and (key.startswith(a) or a in key):
            return k
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_") or "unbekannt"


def to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
    return float(m.group().replace(",", ".")) if m else None


def flag(r):
    v, lo, hi = r.get("value"), r.get("ref_low"), r.get("ref_high")
    if v is None:
        return ""
    if hi is not None and v > hi:
        return "hoch"
    if lo is not None and v < lo:
        return "niedrig"
    return "ok"


def add(date, name, value, unit=None, ref_low=None, ref_high=None, status="ok", document_id=None, source="manuell", note=None):
    p = normalize(name)
    d = PARAMS.get(p)
    vt = str(value).strip()
    db.exe("INSERT OR IGNORE INTO lab_results(date,param,name,value,value_text,unit,ref_low,ref_high,status,document_id,source,note)"
           " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
           (date, p, d[1] if d else name, to_float(value), vt, unit or (d[2] if d else None),
            to_float(ref_low) if ref_low not in (None, "") else (d[3] if d else None),
            to_float(ref_high) if ref_high not in (None, "") else (d[4] if d else None),
            status, document_id, source, note))


def panels_view():
    rows = db.q("SELECT * FROM lab_results WHERE status='ok' ORDER BY date")
    by = {}
    for r in rows:
        r["flag"] = flag(r)
        by.setdefault(r["param"], []).append(r)
    out = []
    for pk, (title, ps) in PANELS.items():
        items = []
        for k, name, unit, lo, hi, _a in ps:
            hist = by.pop(k, [])
            items.append({"key": k, "name": name, "unit": (hist[-1]["unit"] if hist else unit), "lo": lo, "hi": hi,
                          "last": hist[-1] if hist else None, "hist": hist})
        out.append({"key": pk, "title": title, "items": items, "n": sum(len(i["hist"]) for i in items)})
    if by:
        items = [{"key": k, "name": h[-1]["name"], "unit": h[-1]["unit"], "lo": h[-1]["ref_low"], "hi": h[-1]["ref_high"],
                  "last": h[-1], "hist": h} for k, h in sorted(by.items())]
        out.append({"key": "weitere", "title": "Weitere Werte", "items": items, "n": sum(len(i["hist"]) for i in items)})
    return out


def param_options():
    return [(k, v[1], v[2]) for k, v in PARAMS.items()]


# ------------------------------------------------------------------ Befund-Auswertung
EXTRACT_PROMPT = """Lies diesen medizinischen Befund und gib NUR ein JSON-Objekt zurück, ohne Text davor oder danach:
{"datum": "JJJJ-MM-TT oder null (Datum der Untersuchung/Blutentnahme)",
 "laborwerte": [{"name": "...", "wert": "Zahl oder Text wie <0,5", "einheit": "...", "ref_unten": Zahl|null, "ref_oben": Zahl|null}],
 "diagnosen": [{"name": "...", "icd": "falls genannt", "status": "aktiv|Verdacht|chronisch|abgeheilt"}],
 "medikamente": [{"name": "...", "wirkstoff": "...", "dosis": "...", "einnahme": "z. B. 1-0-0", "grund": "..."}],
 "empfehlungen": ["Kontrolle in 6 Monaten", "..."],
 "termine": [{"datum": "JJJJ-MM-TT", "uhrzeit": "HH:MM oder null", "titel": "z. B. Kontrolle Schilddrüse", "arzt": "...", "ort": "...", "anlass": "..."}]}
"termine" nur für konkret genannte künftige Termine mit Datum (Wiedervorstellung, Kontrolltermin).
Regeln: Nur übernehmen, was wirklich im Text steht. Keine Werte raten. Dezimalkomma als Punkt im JSON.
Sonographie-Volumen der Schilddrüse als Laborwert "Schilddrüsenvolumen" in ml, falls angegeben.
"""


def extract(doc_id):
    d = db.one("SELECT * FROM documents WHERE id=?", (doc_id,))
    if not d or not (d.get("content") or "").strip() or not ai.enabled():
        return None
    txt = ai.ask_claude(EXTRACT_PROMPT + f"\nTitel: {d['title']}\nDokumentdatum: {d['date']}\n\nOCR-Text:\n{d['content'][:15000]}",
                        max_tokens=2500)
    m = re.search(r"\{.*\}", txt, re.S)
    data = json.loads(m.group()) if m else {}
    datum = data.get("datum") or d["date"]
    n = 0
    for lv in data.get("laborwerte") or []:
        if not lv.get("name") or lv.get("wert") in (None, ""):
            continue
        add(datum, lv["name"], lv["wert"], lv.get("einheit"), lv.get("ref_unten"), lv.get("ref_oben"),
            status="vorschlag", document_id=doc_id, source=d["title"])
        n += 1
    for dx in data.get("diagnosen") or []:
        if dx.get("name") and not db.one("SELECT 1 FROM diagnoses WHERE lower(name)=lower(?)", (dx["name"],)):
            db.exe("INSERT INTO suggestions(kind,payload,document_id) VALUES ('diagnose',?,?)",
                   (json.dumps({**dx, "since": datum, "doctor": d.get("correspondent")}, ensure_ascii=False), doc_id))
            n += 1
    for me in data.get("medikamente") or []:
        if me.get("name") and not db.one("SELECT 1 FROM medications WHERE lower(name)=lower(?) AND (until IS NULL OR until='')", (me["name"],)):
            db.exe("INSERT INTO suggestions(kind,payload,document_id) VALUES ('medikament',?,?)",
                   (json.dumps({**me, "since": datum, "doctor": d.get("correspondent")}, ensure_ascii=False), doc_id))
            n += 1
    for e in data.get("empfehlungen") or []:
        db.exe("INSERT INTO suggestions(kind,payload,document_id) VALUES ('aufgabe',?,?)",
               (json.dumps({"title": e}, ensure_ascii=False), doc_id))
    termine = 0
    from . import berater
    for t in data.get("termine") or []:
        if t.get("datum") and t["datum"] >= datum and berater._new_appointment(
                {**t, "anlass": t.get("anlass") or f"aus {d['title']}"}, "Befund"):
            termine += 1
    db.exe("UPDATE documents SET extracted=1 WHERE id=?", (doc_id,))
    auff = [lv for lv in (data.get("laborwerte") or []) if _abnormal(lv)]
    if n or termine:
        from . import checks
        msg = f"{d['title']}: {n} Einträge zum Prüfen"
        if auff:
            msg += " · auffällig: " + ", ".join(f"{lv['name']} {lv['wert']}" for lv in auff[:3])
        if termine:
            msg += f" · {termine} neue(r) Termin(e) eingetragen"
        checks.notify("Neuer Befund ausgewertet", msg, "/labor#vorschlaege")
    return n


def _abnormal(lv):
    v, lo, hi = to_float(lv.get("wert")), to_float(lv.get("ref_unten")), to_float(lv.get("ref_oben"))
    return v is not None and ((hi is not None and v > hi) or (lo is not None and v < lo))


def extract_pending():
    for d in db.q("SELECT id FROM documents WHERE paperless_id IS NOT NULL AND COALESCE(extracted,0)=0 "
                  "AND content IS NOT NULL AND content<>''"):
        try:
            extract(d["id"])
        except Exception:  # noqa: BLE001
            pass


def open_suggestions():
    labs = db.q("SELECT l.*, d.title AS doc_title FROM lab_results l LEFT JOIN documents d ON d.id=l.document_id "
                "WHERE l.status='vorschlag' ORDER BY l.date DESC, l.name")
    for r in labs:
        r["flag"] = flag(r)
    other = db.q("SELECT s.*, d.title AS doc_title FROM suggestions s LEFT JOIN documents d ON d.id=s.document_id "
                  "WHERE s.status='offen' ORDER BY s.id")
    for s in other:
        s["data"] = json.loads(s["payload"])
    return labs, other


def accept_suggestion(sid):
    s = db.one("SELECT * FROM suggestions WHERE id=?", (sid,))
    if not s:
        return
    p = json.loads(s["payload"])
    if s["kind"] == "diagnose":
        db.exe("INSERT INTO diagnoses(name,icd,status,since,doctor,notes) VALUES (?,?,?,?,?,?)",
               (p.get("name"), p.get("icd"), p.get("status") or "aktiv", p.get("since"), p.get("doctor"), "aus Befund übernommen"))
    elif s["kind"] == "medikament":
        db.exe("INSERT INTO medications(name,substance,dose,schedule,since,reason,doctor) VALUES (?,?,?,?,?,?,?)",
               (p.get("name"), p.get("wirkstoff"), p.get("dosis"), p.get("einnahme"), p.get("since"), p.get("grund"), p.get("doctor")))
    elif s["kind"] == "termin":
        from . import berater
        berater._new_appointment(p, "Befund")
    elif s["kind"] == "aufgabe":
        db.exe("INSERT INTO tasks(title,notes) VALUES (?,?)", (p.get("title"), "aus Befund"))
    db.exe("UPDATE suggestions SET status='übernommen' WHERE id=?", (sid,))


def lab_markdown():
    L = []
    for p in panels_view():
        vals = [i for i in p["items"] if i["last"]]
        if not vals:
            continue
        L.append(f"### {p['title']}")
        for i in vals:
            hist = ", ".join(f"{h['date']}: {h['value_text']}" for h in i["hist"][-5:])
            ref = f" (Ref. {i['lo'] if i['lo'] is not None else ''}–{i['hi'] if i['hi'] is not None else ''})"
            L.append(f"- {i['name']} [{i['unit'] or ''}]{ref}: {hist}" + (f" → zuletzt {i['last']['flag']}" if i["last"]["flag"] not in ("", "ok") else ""))
    return L
