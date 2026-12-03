"""Importe: Apple-Health-Export (ZIP/XML), Impfpass (HL7 CDA), bestehende health_archive.db."""
import sqlite3
import threading
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import db

STATUS = {"running": False, "message": "Bereit.", "log": []}
_lock = threading.Lock()

Q = "HKQuantityTypeIdentifier"
VITAL_TYPES = {
    Q + "BodyMass": "Gewicht",
    Q + "BodyMassIndex": "BMI",
    Q + "BodyFatPercentage": "Körperfett",
    Q + "LeanBodyMass": "Magermasse",
    Q + "Height": "Größe",
    Q + "BloodPressureSystolic": "Blutdruck systolisch",
    Q + "BloodPressureDiastolic": "Blutdruck diastolisch",
    Q + "RestingHeartRate": "Ruhepuls",
    Q + "WalkingHeartRateAverage": "Gehpuls Ø",
    Q + "HeartRateVariabilitySDNN": "HRV (SDNN)",
    Q + "OxygenSaturation": "Sauerstoffsättigung",
    Q + "RespiratoryRate": "Atemfrequenz",
    Q + "BodyTemperature": "Körpertemperatur",
    Q + "BloodGlucose": "Blutzucker",
    Q + "VO2Max": "VO2max",
}
C = "HKCategoryTypeIdentifier"
SYMPTOMS = {
    "AbdominalCramps": "Bauchkrämpfe", "Bloating": "Blähungen", "ChestTightnessOrPain": "Brustschmerz/-enge",
    "Chills": "Schüttelfrost", "Constipation": "Verstopfung", "Coughing": "Husten", "Diarrhea": "Durchfall",
    "Dizziness": "Schwindel", "Fainting": "Ohnmacht", "Fatigue": "Erschöpfung", "Fever": "Fieber",
    "GeneralizedBodyAche": "Gliederschmerzen", "Headache": "Kopfschmerzen", "Heartburn": "Sodbrennen",
    "LossOfSmell": "Geruchsverlust", "LossOfTaste": "Geschmacksverlust", "LowerBackPain": "Rückenschmerzen",
    "Nausea": "Übelkeit", "NightSweats": "Nachtschweiß", "RapidPoundingOrFlutteringHeartbeat": "Herzrasen",
    "RunnyNose": "Schnupfen", "ShortnessOfBreath": "Atemnot", "SinusCongestion": "Nebenhöhlen",
    "SkippedHeartbeat": "Herzstolpern", "SleepChanges": "Schlafveränderung", "SoreThroat": "Halsschmerzen",
    "Vomiting": "Erbrechen", "Wheezing": "Pfeifende Atmung", "MoodChanges": "Stimmungsschwankungen",
}
SEVERITY = {"HKCategoryValueSeverityNotPresent": 0, "HKCategoryValueSeverityMild": 3,
            "HKCategoryValueSeverityModerate": 5, "HKCategoryValueSeveritySevere": 8,
            "HKCategoryValueSeverityUnspecified": None}

VACCINE_DISEASES = [
    ("boostrix polio", "Tetanus, Diphtherie, Keuchhusten, Polio"), ("repevax", "Tetanus, Diphtherie, Keuchhusten, Polio"),
    ("boostrix", "Tetanus, Diphtherie, Keuchhusten"), ("covaxis", "Tetanus, Diphtherie, Keuchhusten"),
    ("dtp", "Tetanus, Diphtherie, Keuchhusten"), ("tdap", "Tetanus, Diphtherie, Keuchhusten"),
    ("dt/td", "Tetanus, Diphtherie"), ("td-impfstoff", "Tetanus, Diphtherie"), ("td-pur", "Tetanus, Diphtherie"),
    ("tetanol", "Tetanus"), ("tetagam", "Tetanus (Immunglobulin)"),
    ("polio", "Polio"), ("ipv", "Polio"), ("rubeovax", "Masern"), ("mmr", "Masern, Mumps, Röteln"),
    ("priorix", "Masern, Mumps, Röteln"), ("comirnaty", "COVID-19"), ("spikevax", "COVID-19"),
    ("nuvaxovid", "COVID-19"), ("twinrix", "Hepatitis A, Hepatitis B"), ("havrix", "Hepatitis A"),
    ("vaqta", "Hepatitis A"), ("engerix", "Hepatitis B"), ("hbvaxpro", "Hepatitis B"),
    ("ixiaro", "Japanische Enzephalitis"), ("typhim", "Typhus"), ("vivotif", "Typhus"),
    ("stamaril", "Gelbfieber"), ("rabipur", "Tollwut"), ("verorab", "Tollwut"),
    ("fsme", "FSME"), ("encepur", "FSME"), ("influ", "Influenza"), ("vaxigrip", "Influenza"),
    ("efluelda", "Influenza"), ("shingrix", "Gürtelrose"), ("pneumovax", "Pneumokokken"),
    ("prevenar", "Pneumokokken"), ("vaxneuvance", "Pneumokokken"), ("dukoral", "Cholera"),
]


def vaccine_diseases(name):
    n = (name or "").lower()
    for key, dis in VACCINE_DISEASES:
        if key in n:
            return dis
    return None


def to_utc(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z").astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return s


def fnum(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _log(msg):
    STATUS["message"] = msg
    STATUS["log"].append(f"{datetime.now():%H:%M:%S} {msg}")
    STATUS["log"] = STATUS["log"][-40:]


# ---------------------------------------------------------------- Apple Health
def import_apple_stream(fileobj):
    """Parst export.xml speicherschonend und schreibt in die DB. Gibt Zähler zurück."""
    con = sqlite3.connect(db.DB_PATH, timeout=60)
    sql = {
        "v": "INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
        "bp": "INSERT OR IGNORE INTO blood_pressure(start_utc,systolic,diastolic,unit,source) VALUES (?,?,?,?,?)",
        "s": "INSERT INTO symptoms(date,symptom,severity,duration,notes) SELECT ?,?,?,?,? "
             "WHERE NOT EXISTS (SELECT 1 FROM symptoms WHERE date=? AND symptom=? AND notes=?)",
    }
    buf = {"v": [], "bp": [], "s": []}
    n = {"v": 0, "bp": 0, "s": 0}

    def flush(force=False):
        for k, rows in buf.items():
            if rows and (force or len(rows) >= 5000):
                con.executemany(sql[k], rows)
                n[k] += len(rows)
                rows.clear()
        con.commit()

    root = None
    corr = 0
    seen = 0
    for event, el in ET.iterparse(fileobj, events=("start", "end")):
        tag = el.tag
        if event == "start":
            if root is None:
                root = el
            if tag == "Correlation":
                corr += 1
            continue
        a = el.attrib
        if tag == "Record":
            t = a.get("type", "")
            if t in VITAL_TYPES:
                buf["v"].append((t, VITAL_TYPES[t], fnum(a.get("value")), a.get("unit"),
                                 to_utc(a.get("startDate")), to_utc(a.get("endDate")), a.get("sourceName")))
            elif t.startswith(C) and t[len(C):] in SYMPTOMS:
                d = to_utc(a.get("startDate")) or ""
                name = SYMPTOMS[t[len(C):]]
                note = f"Apple Health ({a.get('sourceName', '')})"
                sev = SEVERITY.get(a.get("value"))
                buf["s"].append((d[:10], name, sev, None, note, d[:10], name, note))
            seen += 1
            if seen % 500_000 == 0:
                _log(f"Apple Health: {seen:,} Einträge gelesen …".replace(",", "."))
            if corr == 0:
                el.clear()
        elif tag == "Correlation":
            if a.get("type") == "HKCorrelationTypeIdentifierBloodPressure":
                sy = di = unit = None
                for r in el.iter("Record"):
                    rt = r.get("type", "")
                    if rt.endswith("Systolic"):
                        sy, unit = fnum(r.get("value")), r.get("unit")
                    elif rt.endswith("Diastolic"):
                        di = fnum(r.get("value"))
                buf["bp"].append((to_utc(a.get("startDate")), sy, di, unit, a.get("sourceName")))
            corr -= 1
            el.clear()
        elif tag in ("Workout", "ActivitySummary", "ClinicalRecord"):
            el.clear()
        if root is not None and corr == 0 and el is not root and len(root) > 1000:
            root.clear()
        flush()
    flush(True)
    con.close()
    return {"Messwerte": n["v"], "Blutdruck": n["bp"], "Symptome": n["s"]}


def import_apple_file(path: Path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = [i for i in z.namelist() if i.lower().endswith("/export.xml") or i.lower() == "export.xml"]
            if not names:
                raise ValueError("In der ZIP-Datei wurde keine export.xml gefunden.")
            with z.open(names[0]) as f:
                return import_apple_stream(f)
    with open(path, "rb") as f:
        return import_apple_stream(f)


# ---------------------------------------------------------------- Impfpass
def import_impfpass(path: Path):
    h = "{urn:hl7-org:v3}"
    root = ET.parse(path).getroot()
    rows = []
    for sa in root.iter(h + "substanceAdministration"):
        et = sa.find(h + "effectiveTime")
        d = et.get("value") if et is not None else None
        if not d:
            continue
        date = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
        mc = sa.find(f".//{h}manufacturedMaterial/{h}code")
        vac = mc.get("displayName") if mc is not None else None
        batch = doctor = practice = None
        for ob in sa.findall(f"{h}entryRelationship/{h}observation"):
            code_el = ob.find(h + "code")
            code = code_el.get("code") if code_el is not None else None
            val = ob.find(h + "value")
            if code == "CHG" and val is not None and val.get("nullFlavor") is None:
                batch = val.get("value") or val.get("code") or (val.text or "").strip() or None
            if code == "DOC":
                ae = ob.find(f"{h}performer/{h}assignedEntity")
                if ae is not None:
                    nm = ae.find(f"{h}assignedPerson/{h}name")
                    if nm is not None:
                        doctor = " ".join((e.text or "").strip() for e in nm if (e.text or "").strip()) or None
                    org = ae.find(f"{h}representedOrganization/{h}name")
                    if org is not None and (org.text or "").strip():
                        practice = org.text.strip()
        rows.append((date, vac, vaccine_diseases(vac), batch, doctor, practice, path.name))
    with db.connect() as con:
        before = con.execute("SELECT COUNT(*) FROM vaccinations").fetchone()[0]
        con.executemany("INSERT OR IGNORE INTO vaccinations(date,vaccine,diseases,batch,doctor,practice,source) "
                        "VALUES (?,?,?,?,?,?,?)", rows)
        after = con.execute("SELECT COUNT(*) FROM vaccinations").fetchone()[0]
    return {"Impfungen gelesen": len(rows), "neu": after - before}


# ---------------------------------------------------------------- alte Datenbank
def import_archive_db(path: Path):
    src = sqlite3.connect(path)
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    src.close()
    res = {}
    with db.connect() as con:
        con.execute("ATTACH DATABASE ? AS old", (str(path),))
        if "vitals" in tables:
            c = con.execute("INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) "
                            "SELECT type,label,value,unit,start_utc,end_utc,source FROM old.vitals")
            res["Messwerte"] = c.rowcount
        if "blood_pressure" in tables:
            c = con.execute("INSERT OR IGNORE INTO blood_pressure(start_utc,systolic,diastolic,unit,source) "
                            "SELECT start_utc,systolic,diastolic,unit,source FROM old.blood_pressure")
            res["Blutdruck"] = c.rowcount
        if "vaccinations" in tables:
            c = con.execute("INSERT OR IGNORE INTO vaccinations(date,vaccine,diseases,batch,doctor,practice,source) "
                            "SELECT date,vaccine,diseases,batch,doctor,practice,source FROM old.vaccinations")
            res["Impfungen"] = c.rowcount
        con.commit()
        con.execute("DETACH DATABASE old")
    return res


# ---------------------------------------------------------------- Hintergrund-Job
def run_import(path: Path, kind: str):
    def job():
        with _lock:
            STATUS["running"] = True
            _log(f"Import gestartet: {path.name}")
            try:
                if kind == "apple":
                    res = import_apple_file(path)
                elif kind == "impfpass":
                    res = import_impfpass(path)
                elif kind == "archive":
                    res = import_archive_db(path)
                else:
                    raise ValueError("Unbekannter Dateityp")
                _log("Fertig: " + ", ".join(f"{k} {v}" for k, v in res.items()))
            except Exception as e:  # noqa: BLE001
                _log(f"Fehler: {e}")
            finally:
                STATUS["running"] = False
                try:
                    path.unlink()
                except OSError:
                    pass

    threading.Thread(target=job, daemon=True).start()


def detect_kind(filename: str, head: bytes) -> str:
    fn = filename.lower()
    if head.startswith(b"SQLite format 3"):
        return "archive"
    if head.startswith(b"PK"):
        return "apple"
    if b"ClinicalDocument" in head or "impf" in fn:
        return "impfpass"
    if b"HealthData" in head or fn.endswith(".xml"):
        return "apple"
    raise ValueError("Dateityp nicht erkannt. Erlaubt: Apple-Health-Export (ZIP/XML), Impfpass-XML, health_archive.db")
