"""Home-Assistant-Anbindung: Kalender (CAL_share) und Sensoren (Health Bridge)."""
import os
from datetime import datetime, timedelta, timezone

import httpx

from . import db

HA_URL = os.environ.get("HA_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
HA_CALENDAR = os.environ.get("HA_CALENDAR", "calendar.cal_share")
HA_SENSORS = [s.strip() for s in os.environ.get(
    "HA_SENSORS",
    "sensor.body_mass_martin,sensor.resting_heart_rate_martin,sensor.heart_rate_martin,"
    "sensor.steps_martin,sensor.active_calories_martin,sensor.last_sync_time_martin").split(",") if s.strip()]

# Sensoren, die dauerhaft ins Archiv übernommen werden (HA-Sensor -> Apple-Typ, Bezeichnung)
ARCHIVE_SENSORS = {
    "sensor.body_mass_martin": ("HKQuantityTypeIdentifierBodyMass", "Gewicht"),
    "sensor.resting_heart_rate_martin": ("HKQuantityTypeIdentifierRestingHeartRate", "Ruhepuls"),
}

# Personenwaage (Renpho QN-Scale, per Bluetooth in HA): Sensor-Endung -> (Typ, Bezeichnung, Einheit, Faktor)
SCALE_PREFIX = os.environ.get("HA_SCALE_PREFIX", "sensor.bad_qn_scale_a4_c1_38_cb_ba_69_martin_s_")
SCALE_SOURCE = "Waage (HA)"
_Q = "HKQuantityTypeIdentifier"
SCALE_SENSORS = {
    "weight": (_Q + "BodyMass", "Gewicht", "kg", 1),
    "body_mass_index": (_Q + "BodyMassIndex", "BMI", "count", 1),
    "body_fat_percentage": (_Q + "BodyFatPercentage", "Körperfett", "%", 0.01),
    "fat_free_mass": (_Q + "LeanBodyMass", "Magermasse", "kg", 1),
    "muscle_mass": ("HAScaleMuscleMass", "Muskelmasse", "kg", 1),
    "body_water_percentage": ("HAScaleBodyWater", "Körperwasser", "%", 1),
    "bone_mass": ("HAScaleBoneMass", "Knochenmasse", "kg", 1),
    "basal_metabolic_rate": ("HAScaleBMR", "Grundumsatz", "kcal", 1),
    "protein_percentage": ("HAScaleProtein", "Eiweiß", "%", 1),
    "skeletal_muscle_percentage": ("HAScaleSkeletalMuscle", "Skelettmuskel", "%", 1),
}
# Diese vier gehen zusätzlich zurück nach Apple Health (iOS-App schreibt sie)
SCALE_TO_APPLE = [v[0] for k, v in SCALE_SENSORS.items() if v[0].startswith(_Q)]

DEFAULT_KEYWORDS = ("arzt, ärzt, dr., praxis, klinik, krankenhaus, physio, impf, blutabnahme, blutentnahme, "
                    "implant, nuklear, schilddr, szintigr, doctolib, therap, vorsorge, kardiolog, orthopäd, "
                    "dermatolog, radiolog, urolog, scherer, brunotte, sperber, gienapp, piter, holtz")


def enabled():
    return bool(HA_URL and HA_TOKEN)


def _get(path, params=None):
    r = httpx.get(f"{HA_URL}{path}", params=params, timeout=15,
                  headers={"Authorization": f"Bearer {HA_TOKEN}"})
    r.raise_for_status()
    return r.json()


def keywords():
    raw = db.get_setting("calendar_keywords", DEFAULT_KEYWORDS)
    return [k.strip().lower() for k in raw.split(",") if k.strip()]


def is_medical(summary, location=""):
    s = f"{summary or ''} {location or ''}".lower()
    return any(k in s for k in keywords())


def calendar_events(days_back=30, days_ahead=120):
    if not enabled():
        return []
    now = datetime.now(timezone.utc)
    data = _get(f"/api/calendars/{HA_CALENDAR}", {
        "start": (now - timedelta(days=days_back)).isoformat(),
        "end": (now + timedelta(days=days_ahead)).isoformat(),
    })
    events = []
    for e in data:
        st, en = e.get("start", {}), e.get("end", {})
        start = st.get("dateTime") or st.get("date")
        events.append({
            "start": start,
            "date": start[:10],
            "time": start[11:16] if "T" in start else "",
            "end": en.get("dateTime") or en.get("date"),
            "summary": (e.get("summary") or "").strip(),
            "location": (e.get("location") or "").strip(),
            "uid": f"{start}|{(e.get('summary') or '').strip()}",
            "medical": is_medical(e.get("summary"), e.get("location")),
        })
    events.sort(key=lambda x: x["start"])
    return events


def sync_calendar_appointments():
    """Arztähnliche Kalendertermine automatisch als Termin anlegen (idempotent)."""
    created = 0
    for e in calendar_events(days_back=60, days_ahead=180):
        if not e["medical"]:
            continue
        title = e["summary"].split(" – ")[0].strip()
        with db.connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO appointments(date,time,title,location,calendar_uid,status) VALUES (?,?,?,?,?,?)",
                (e["date"], e["time"], title, e["location"], e["uid"],
                 "geplant" if e["date"] >= datetime.now().strftime("%Y-%m-%d") else "erledigt"))
            created += cur.rowcount
    return created


def sensor_states():
    if not enabled():
        return []
    out = []
    for ent in HA_SENSORS:
        try:
            s = _get(f"/api/states/{ent}")
            out.append({
                "entity_id": ent,
                "name": s["attributes"].get("friendly_name", ent),
                "state": s["state"],
                "unit": s["attributes"].get("unit_of_measurement", ""),
                "updated": s.get("last_updated", "")[:16].replace("T", " "),
            })
        except Exception:  # noqa: BLE001
            out.append({"entity_id": ent, "name": ent, "state": "nicht erreichbar", "unit": "", "updated": ""})
    return out


def archive_sensors():
    """Aktuelle HA-Werte ins Archiv übernehmen (Zeitstempel = letzte Änderung in HA)."""
    if not enabled():
        return 0
    n = 0
    for ent, (typ, label) in ARCHIVE_SENSORS.items():
        try:
            s = _get(f"/api/states/{ent}")
            val = float(s["state"])
        except Exception:  # noqa: BLE001
            continue
        ts = datetime.fromisoformat(s["last_changed"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        n += db.exe_count(
            "INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
            (typ, label, val, s["attributes"].get("unit_of_measurement"), ts, ts, "Home Assistant"))
    return n + archive_scale() + archive_brush()


def _median_weight():
    rows = db.q("SELECT value FROM vitals WHERE type=? AND start_utc>=? ORDER BY value",
                (_Q + "BodyMass", (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    vals = [r["value"] for r in rows if r["value"]]
    return vals[len(vals) // 2] if len(vals) >= 5 else None


def cleanup_weight():
    """Fremdmessungen (z. B. Partnerin auf der Waage) entfernen: Gewicht >10 % neben dem Median der letzten 60 Tage."""
    m = _median_weight()
    try:
        lo = float(db.get_setting("gewicht_min", "80"))
    except ValueError:
        lo = 0
    bad = db.q("SELECT start_utc FROM vitals WHERE type=? AND value<?", (_Q + "BodyMass", lo))
    if m:
        bad += db.q("SELECT start_utc FROM vitals WHERE type=? AND ABS(value-?)/? > 0.10", (_Q + "BodyMass", m, m))
    n = 0
    types = [v[0] for v in SCALE_SENSORS.values()]
    for r in bad:
        minute = r["start_utc"][:16]
        for t in types:
            n += db.exe_count("DELETE FROM vitals WHERE type=? AND substr(start_utc,1,16)=? AND source=?",
                              (t, minute, SCALE_SOURCE))
        n += db.exe_count("DELETE FROM vitals WHERE type=? AND start_utc=?", (_Q + "BodyMass", r["start_utc"]))
    return n


def archive_scale():
    """Waagenwerte aus HA übernehmen (Zeitstempel = letzte Änderung; identische Werte werden ignoriert)."""
    n = 0
    m = _median_weight()
    try:
        w = float(_get(f"/api/states/{SCALE_PREFIX}weight")["state"])
        if w < float(db.get_setting("gewicht_min", "80")) or (m and abs(w - m) / m > 0.10):
            return 0  # vermutlich andere Person auf der Waage – ganze Messung verwerfen
    except Exception:  # noqa: BLE001
        pass
    for suffix, (typ, label, unit, factor) in SCALE_SENSORS.items():
        try:
            s = _get(f"/api/states/{SCALE_PREFIX}{suffix}")
            val = round(float(s["state"]) * factor, 4)
        except Exception:  # noqa: BLE001
            continue
        ts = datetime.fromisoformat(s["last_changed"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        n += db.exe_count(
            "INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
            (typ, label, val, unit, ts, ts, SCALE_SOURCE))
    return n


BRUSH = "sensor.io_series_d269"  # Oral-B iO (HA-Integration oralb)


def archive_brush():
    """Putzsitzungen aus dem HA-Verlauf (Sensor 'Dauer') als Messwert Zähneputzen (Minuten) übernehmen."""
    if not enabled():
        return 0
    start = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    try:
        data = _get(f"/api/history/period/{start}", {"filter_entity_id": BRUSH + "_dauer",
                                                      "minimal_response": "1", "no_attributes": "1"})
    except Exception:  # noqa: BLE001
        return 0
    n, cur = 0, None
    pts = (data[0] if data else []) + [{"state": "0", "last_changed": None}]
    for p in pts:
        try:
            v = float(p["state"])
        except (TypeError, ValueError):
            continue
        if v > 0:
            if cur is None:
                cur = {"start": p.get("last_changed"), "max": v}
            cur["max"] = max(cur["max"], v)
        elif cur:
            if cur["start"] and cur["max"] >= 20:
                ts = datetime.fromisoformat(cur["start"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                n += db.exe_count(
                    "INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
                    (_Q + "HAToothbrushing", "Zähneputzen", round(cur["max"] / 60, 2), "min", ts, ts, "Zahnbürste (HA)"))
            cur = None
    try:
        b = float(_get(f"/api/states/{BRUSH}_batterie")["state"])
        day = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
        n += db.exe_count(
            "INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
            (_Q + "HAToothbrushBattery", "Zahnbürste Akku", b, "%", day, day, "Zahnbürste (HA)"))
    except Exception:  # noqa: BLE001
        pass
    return n


def status():
    if not enabled():
        return "nicht konfiguriert (HA_URL / HA_TOKEN fehlen)"
    try:
        _get("/api/")
        return "verbunden"
    except Exception as e:  # noqa: BLE001
        return f"Fehler: {e}"
