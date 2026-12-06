"""API v1 für die iPhone-App: HealthKit-Rohdaten, Steuerung, Dokumente.

Prinzip: Die App ist ein dünner Sammler. Was sie synchronisiert, legt GET /api/v1/config fest –
Änderungen hier wirken ohne neue App-Version.
"""
import hmac
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from . import db, ha, importers

API_VERSION = 1
MIN_APP_VERSION = "1.0.0"

router = APIRouter(prefix="/api/v1")

MAX_DOC_BYTES = 100 << 20      # 100 MB je Dokument
MAX_IMPORT_BYTES = 10 << 30    # 10 GB je Import-Datei


async def save_upload(file: UploadFile, dest: Path, limit: int, chunk_size: int = 1 << 20) -> bytes:
    """Schreibt den Upload nach dest, bricht über limit mit 413 ab und gibt die ersten 4096 Bytes zurück."""
    head, size = b"", 0
    try:
        with open(dest, "wb") as out:
            while chunk := await file.read(chunk_size):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"Datei zu groß (max. {limit >> 30} GB)." if limit >= 1 << 30 else f"Datei zu groß (max. {limit >> 20} MB).")
                if not head:
                    head = chunk[:4096]
                out.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return head

Q = "HKQuantityTypeIdentifier"
C = "HKCategoryTypeIdentifier"

# Was die App liest: Typ, Einheit, Art, Tage Historie beim ersten Abgleich (0 = alles)
SYNC_TYPES = [
    {"id": Q + "BodyMass", "unit": "kg", "kind": "quantity", "history_days": 0},
    {"id": Q + "BodyMassIndex", "unit": "count", "kind": "quantity", "history_days": 0},
    {"id": Q + "BodyFatPercentage", "unit": "%", "kind": "quantity", "history_days": 0},
    {"id": Q + "LeanBodyMass", "unit": "kg", "kind": "quantity", "history_days": 0},
    {"id": Q + "Height", "unit": "cm", "kind": "quantity", "history_days": 0},
    {"id": Q + "RestingHeartRate", "unit": "count/min", "kind": "quantity", "history_days": 0},
    {"id": Q + "WalkingHeartRateAverage", "unit": "count/min", "kind": "quantity", "history_days": 0},
    {"id": Q + "HeartRateVariabilitySDNN", "unit": "ms", "kind": "quantity", "history_days": 0},
    {"id": Q + "HeartRate", "unit": "count/min", "kind": "quantity", "history_days": 30},
    {"id": Q + "OxygenSaturation", "unit": "%", "kind": "quantity", "history_days": 0},
    {"id": Q + "RespiratoryRate", "unit": "count/min", "kind": "quantity", "history_days": 0},
    {"id": Q + "BodyTemperature", "unit": "degC", "kind": "quantity", "history_days": 0},
    {"id": Q + "BloodGlucose", "unit": "mg/dL", "kind": "quantity", "history_days": 0},
    {"id": Q + "VO2Max", "unit": "ml/(kg*min)", "kind": "quantity", "history_days": 0},
    {"id": Q + "BloodPressureSystolic", "unit": "mmHg", "kind": "quantity", "history_days": 0},
    {"id": Q + "BloodPressureDiastolic", "unit": "mmHg", "kind": "quantity", "history_days": 0},
    {"id": Q + "StepCount", "unit": "count", "kind": "quantity", "history_days": 90, "aggregate": "day"},
    {"id": Q + "ActiveEnergyBurned", "unit": "kcal", "kind": "quantity", "history_days": 90, "aggregate": "day"},
    {"id": Q + "DistanceWalkingRunning", "unit": "km", "kind": "quantity", "history_days": 90, "aggregate": "day"},
    {"id": Q + "AppleExerciseTime", "unit": "min", "kind": "quantity", "history_days": 90, "aggregate": "day"},
    {"id": C + "SleepAnalysis", "unit": None, "kind": "category", "history_days": 365},
] + [{"id": C + s, "unit": None, "kind": "category", "history_days": 0} for s in importers.SYMPTOMS]

# Health-Berechtigungen, die die App in Version 1 anfragt (Obermenge von SYNC_TYPES)
EXTRA_PERMISSION_TYPES = [Q + "FlightsClimbed", Q + "DietaryWater", C + "MindfulSession", "HKWorkoutTypeIdentifier"]

DAILY_TYPES = {t["id"] for t in SYNC_TYPES if t.get("aggregate") == "day"}
DAILY_LABELS = {Q + "StepCount": "Schritte", Q + "ActiveEnergyBurned": "Aktivkalorien",
                Q + "DistanceWalkingRunning": "Strecke", Q + "AppleExerciseTime": "Trainingsminuten"}

# HA-Sensoren, die nach jedem Abgleich aktualisiert werden
HA_SENSORS = {
    Q + "BodyMass": ("sensor.ha_health_gewicht", "Gewicht", "kg", "weight", 1),
    Q + "RestingHeartRate": ("sensor.ha_health_ruhepuls", "Ruhepuls", "bpm", None, 1),
    Q + "HeartRateVariabilitySDNN": ("sensor.ha_health_hrv", "HRV", "ms", None, 1),
    Q + "OxygenSaturation": ("sensor.ha_health_sauerstoff", "Sauerstoffsättigung", "%", None, 100),
    Q + "BloodPressureSystolic": ("sensor.ha_health_blutdruck_sys", "Blutdruck systolisch", "mmHg", None, 1),
    Q + "BloodPressureDiastolic": ("sensor.ha_health_blutdruck_dia", "Blutdruck diastolisch", "mmHg", None, 1),
}


# ------------------------------------------------------------------ Token & Steuerung
def api_token():
    t = db.get_setting("api_token", "")
    if not t:
        t = secrets.token_urlsafe(32)
        db.set_setting("api_token", t)
    return t


def resync_token():
    t = db.get_setting("resync_token", "")
    if not t:
        t = secrets.token_hex(4)
        db.set_setting("resync_token", t)
    return t


def check_token(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return bool(tok) and hmac.compare_digest(tok, api_token())


def base_url():
    p = db.DATA_DIR / "tailscale" / "url.txt"
    if p.exists():
        return p.read_text().strip()
    return db.get_setting("base_url", "https://ha-health.hound-degree.ts.net")


@router.get("/config")
def config():
    return {
        "api_version": API_VERSION,
        "min_app_version": MIN_APP_VERSION,
        "resync_token": resync_token(),
        "web_url": "/",
        "background_frequency": "immediate",
        "batch_size": 2000,
        "sync_types": SYNC_TYPES,
        "permission_types": [t["id"] for t in SYNC_TYPES] + EXTRA_PERMISSION_TYPES,
        "message": db.get_setting("app_message", ""),
    }


@router.get("/status")
def status():
    return {
        "server_time": datetime.now(timezone.utc).isoformat(),
        "samples": db.one("SELECT COUNT(*) n FROM hk_samples")["n"],
        "devices": db.q("SELECT * FROM app_devices ORDER BY last_seen DESC"),
    }


# ------------------------------------------------------------------ HealthKit
def _utc(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


@router.post("/healthkit/samples")
async def healthkit_samples(request: Request):
    body = await request.json()
    dev = body.get("device") or {}
    samples = body.get("samples") or []
    if not isinstance(samples, list):
        raise HTTPException(400, "samples muss eine Liste sein")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw, vit, sym, deleted = [], [], [], []
    bp = {}
    for s in samples:
        uuid, typ = s.get("uuid"), s.get("type")
        if not uuid or not typ:
            continue
        if s.get("deleted"):
            deleted.append((uuid,))
            continue
        start, end = _utc(s.get("start")), _utc(s.get("end"))
        val = s.get("value")
        val = float(val) if isinstance(val, (int, float)) else None
        raw.append((uuid, typ, s.get("kind"), val, None if val is not None else str(s.get("value")),
                    s.get("unit"), start, end, s.get("source"), json.dumps(s.get("metadata") or {}), now))
        if (s.get("metadata") or {}).get("HAHealthOrigin") or s.get("source") == "HA Health":
            continue  # von dieser App selbst geschrieben (Waage) – nicht zurückspielen
        if typ in importers.VITAL_TYPES and val is not None and start:
            vit.append((typ, importers.VITAL_TYPES[typ], val, s.get("unit"), start, end, s.get("source") or "iPhone"))
            if typ.endswith("BloodPressureSystolic") or typ.endswith("BloodPressureDiastolic"):
                bp.setdefault((start, s.get("source") or "iPhone"), {})["sys" if typ.endswith("Systolic") else "dia"] = val
        elif typ.startswith(C) and typ[len(C):] in importers.SYMPTOMS and start:
            name = importers.SYMPTOMS[typ[len(C):]]
            note = f"Apple Health ({s.get('source') or 'iPhone'})"
            sev = {1: 3, 2: 5, 3: 8, 4: 0}.get(int(val)) if val is not None else None
            sym.append((start[:10], name, sev, None, note, start[:10], name, note))
    with db.connect() as con:
        before = con.execute("SELECT COUNT(*) FROM hk_samples").fetchone()[0]
        con.executemany("INSERT OR IGNORE INTO hk_samples(uuid,type,kind,value,value_text,unit,start_utc,end_utc,"
                        "source,metadata,received_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)", raw)
        inserted = con.execute("SELECT COUNT(*) FROM hk_samples").fetchone()[0] - before
        if deleted:
            con.executemany("DELETE FROM hk_samples WHERE uuid=?", deleted)
        con.executemany("INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) "
                        "VALUES (?,?,?,?,?,?,?)", vit)
        for (start, src), v in bp.items():
            if "sys" in v and "dia" in v:
                con.execute("INSERT OR IGNORE INTO blood_pressure(start_utc,systolic,diastolic,unit,source) "
                            "VALUES (?,?,?,?,?)", (start, v["sys"], v["dia"], "mmHg", src))
        if sym:
            con.executemany("INSERT INTO symptoms(date,symptom,severity,duration,notes) SELECT ?,?,?,?,? "
                            "WHERE NOT EXISTS (SELECT 1 FROM symptoms WHERE date=? AND symptom=? AND notes=?)", sym)
        if dev.get("id"):
            con.execute("INSERT INTO app_devices(id,name,app_version,last_seen,last_batch) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, app_version=excluded.app_version, "
                        "last_seen=excluded.last_seen, last_batch=excluded.last_batch",
                        (dev["id"], dev.get("name"), dev.get("app_version"), now, len(samples)))
    _rebuild_daily({s.get("type") for s in samples} & DAILY_TYPES)
    try:
        push_sensors()
    except Exception:  # noqa: BLE001
        pass
    return {"received": len(samples), "inserted": inserted, "deleted": len(deleted)}


@router.get("/outbox")
def outbox(after: int = 0, limit: int = 100):
    """Waagenwerte aus HA, die die iOS-App nach Apple Health schreiben soll."""
    marks = ",".join("?" * len(ha.SCALE_TO_APPLE))
    rows = db.q(f"SELECT id,type,value,unit,start_utc FROM vitals WHERE source=? AND id>? AND type IN ({marks}) "
                "ORDER BY id LIMIT ?", (ha.SCALE_SOURCE, after, *ha.SCALE_TO_APPLE, min(limit, 500)))
    return {"items": rows}


def _rebuild_daily(types):
    """Tagessummen (Schritte, Kalorien …) aus den Rohdaten neu berechnen (Ortszeit Berlin ≈ UTC+1)."""
    for t in types:
        rows = db.q("SELECT substr(datetime(start_utc,'+1 hour'),1,10) d, SUM(value) v, MAX(unit) u FROM hk_samples "
                    "WHERE type=? GROUP BY d", (t,))
        with db.connect() as con:
            for r in rows:
                con.execute("DELETE FROM vitals WHERE type=? AND start_utc=? AND source='iPhone (Tag)'", (t, r["d"]))
                con.execute("INSERT INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
                            (t, DAILY_LABELS.get(t, t), r["v"], r["u"], r["d"], r["d"], "iPhone (Tag)"))


def push_sensors():
    """Aktuelle Werte als HA-Sensoren setzen (Dashboard/Automationen)."""
    if not ha.enabled():
        return
    import httpx
    for typ, (ent, name, unit, dclass, factor) in HA_SENSORS.items():
        r = db.one("SELECT value, start_utc FROM vitals WHERE type=? ORDER BY start_utc DESC LIMIT 1", (typ,))
        if not r:
            continue
        attrs = {"friendly_name": f"HA Health {name}", "unit_of_measurement": unit,
                 "state_class": "measurement", "gemessen": r["start_utc"], "icon": "mdi:heart-pulse"}
        if dclass:
            attrs["device_class"] = dclass
        httpx.post(f"{ha.HA_URL}/api/states/{ent}", timeout=10,
                   headers={"Authorization": f"Bearer {ha.HA_TOKEN}"},
                   json={"state": round(r["value"] * factor, 1), "attributes": attrs})


# ------------------------------------------------------------------ Dokumente
@router.post("/documents")
async def documents(file: UploadFile = File(...), title: str = Form(""), notes: str = Form("")):
    stored = f"{secrets.token_hex(8)}_{Path(file.filename or 'dokument').name}"
    await save_upload(file, db.DATA_DIR / "docs" / stored, MAX_DOC_BYTES)
    did = db.exe("INSERT INTO documents(date,title,filename,stored_name,notes) VALUES (?,?,?,?,?)",
                 (datetime.now().strftime("%Y-%m-%d"), title or file.filename, file.filename, stored,
                  notes or "Eingang (iPhone-App)"))
    return {"id": did}
