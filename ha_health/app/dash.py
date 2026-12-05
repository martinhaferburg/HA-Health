"""Kachel-Übersicht: bis zu ~24 Werte mit Trend und Sparkline aus der vitals-Tabelle."""
from datetime import datetime, timedelta

from . import db

ID = "HKQuantityTypeIdentifier"
# key, Apple-Typ, Label, Icon, Einheit, Faktor, Modus (last|day), Dezimalen, Gruppe, "höher ist besser" (True/False/None)
METRICS = [
    ("ruhepuls", "RestingHeartRate", "Ruhepuls", "❤️", "bpm", 1, "last", 0, "Herz & Kreislauf", False),
    ("puls", "HeartRate", "Puls", "💓", "bpm", 1, "last", 0, "Herz & Kreislauf", None),
    ("hrv", "HeartRateVariabilitySDNN", "HRV", "📈", "ms", 1, "last", 0, "Herz & Kreislauf", True),
    ("gehpuls", "WalkingHeartRateAverage", "Gehpuls Ø", "🚶", "bpm", 1, "last", 0, "Herz & Kreislauf", False),
    ("erholung", "HeartRateRecoveryOneMinute", "Puls-Erholung", "🔄", "bpm", 1, "last", 0, "Herz & Kreislauf", True),
    ("spo2", "OxygenSaturation", "Sauerstoff", "🫁", "%", 100, "last", 0, "Herz & Kreislauf", True),
    ("atemfrequenz", "RespiratoryRate", "Atemfrequenz", "🌬️", "/min", 1, "last", 1, "Herz & Kreislauf", None),
    ("vo2max", "VO2Max", "VO₂max", "🏃", "ml/kg·min", 1, "last", 1, "Herz & Kreislauf", True),
    ("zaehne", "HAToothbrushing", "Zähneputzen", "🪥", "min", 1, "day", 1, "Körper", True),
    ("gewicht", "BodyMass", "Gewicht", "⚖️", "kg", 1, "last", 1, "Körper", None),
    ("bmi", "BodyMassIndex", "BMI", "📏", "", 1, "last", 1, "Körper", None),
    ("koerperfett", "BodyFatPercentage", "Körperfett", "🧍", "%", 100, "last", 1, "Körper", False),
    ("temperatur", "BodyTemperature", "Temperatur", "🌡️", "°C", 1, "last", 1, "Körper", None),
    ("blutzucker", "BloodGlucose", "Blutzucker", "🩸", "mg/dl", 1, "last", 0, "Körper", None),
    ("schritte", "StepCount", "Schritte", "👣", "", 1, "day", 0, "Aktivität", True),
    ("aktivkcal", "ActiveEnergyBurned", "Aktivkalorien", "🔥", "kcal", 1, "day", 0, "Aktivität", True),
    ("grundkcal", "BasalEnergyBurned", "Grundumsatz", "⚡", "kcal", 1, "day", 0, "Aktivität", None),
    ("distanz", "DistanceWalkingRunning", "Strecke", "🗺️", "km", 1, "day", 1, "Aktivität", True),
    ("etagen", "FlightsClimbed", "Etagen", "🪜", "", 1, "day", 0, "Aktivität", True),
    ("training", "AppleExerciseTime", "Training", "💪", "min", 1, "day", 0, "Aktivität", True),
    ("stehen", "AppleStandTime", "Stehen", "🧍‍♂️", "min", 1, "day", 0, "Aktivität", True),
    ("tageslicht", "TimeInDaylight", "Tageslicht", "☀️", "min", 1, "day", 0, "Aktivität", True),
    ("gehtempo", "WalkingSpeed", "Gehtempo", "⏱️", "km/h", 1, "last", 1, "Mobilität", True),
    ("schrittlaenge", "WalkingStepLength", "Schrittlänge", "📐", "cm", 1, "last", 0, "Mobilität", True),
    ("stabilitaet", "AppleWalkingSteadiness", "Gangsicherheit", "🦶", "%", 100, "last", 0, "Mobilität", True),
    ("laerm", "EnvironmentalAudioExposure", "Umgebungslärm", "🔊", "dB", 1, "last", 0, "Mobilität", False),
]
KEYS = {m[0]: (ID + m[1], m[2], m[4], m[5]) for m in METRICS}


def _conv(key, typ, v, unit):
    """Einheiten glätten (Apple liefert teils m statt km, m/s statt km/h …)."""
    if v is None:
        return None
    u = (unit or "").lower()
    if key == "distanz" and u in ("m", "meter"):
        return v / 1000
    if key == "gehtempo" and u in ("m/s",):
        return v * 3.6
    if key == "schrittlaenge" and u in ("m",):
        return v * 100
    return v


def _spark(vals, w=96, h=28):
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1
    pts = [f"{i * w / (len(vals) - 1):.1f},{h - 3 - (v - lo) / rng * (h - 6):.1f}" for i, v in enumerate(vals)]
    return (f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" preserveAspectRatio="none">'
            f'<polyline fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" '
            f'stroke-linecap="round" points="{" ".join(pts)}"/></svg>')


def tiles():
    now = datetime.utcnow()
    since14 = (now - timedelta(days=14)).strftime("%Y-%m-%d")
    since30 = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    today = (now + timedelta(hours=1)).strftime("%Y-%m-%d")
    groups, order = {}, []
    for key, t, label, icon, unit, f, mode, dec, group, good in METRICS:
        typ = ID + t
        last = db.one("SELECT value, unit, start_utc FROM vitals WHERE type=? ORDER BY start_utc DESC LIMIT 1", (typ,))
        if not last:
            continue
        rows = db.q("SELECT substr(start_utc,1,10) d, "
                    + ("SUM(value)" if mode == "day" else "AVG(value)") +
                    " v, MAX(unit) u FROM vitals WHERE type=? AND start_utc>=? GROUP BY d ORDER BY d", (typ, since14))
        series = [(r["d"], _conv(key, typ, r["v"], r["u"]) * f) for r in rows if r["v"] is not None]
        if mode == "day":
            if not series:
                continue
            d, val = series[-1]
        else:
            val = _conv(key, typ, last["value"], last["unit"]) * f
            d = last["start_utc"][:10]
        a = db.one("SELECT AVG(value) a FROM vitals WHERE type=? AND start_utc>=?", (typ, since30))
        avg = _conv(key, typ, a["a"], last["unit"]) * f if a and a["a"] is not None else None
        if mode == "day" and series:
            vs = [v for _, v in series]
            avg = sum(vs) / len(vs)
        trend = cls = ""
        if avg and val is not None and avg != 0:
            diff = (val - avg) / abs(avg) * 100
            if abs(diff) >= 3:
                trend = ("▲" if diff > 0 else "▼") + f" {abs(diff):.0f} %"
                cls = "" if good is None else ("up" if (diff > 0) == good else "down")
        shown = f"{val:,.{dec}f}".replace(",", "’") if mode == "day" and dec == 0 else f"{val:.{dec}f}"
        if group not in groups:
            groups[group] = []
            order.append(group)
        groups[group].append({
            "key": key, "label": label, "icon": icon, "unit": unit, "value": shown, "trend": trend, "cls": cls,
            "date": "" if d == today else f"{d[8:10]}.{d[5:7]}.", "spark": _spark([v for _, v in series]),
            "avg": None if avg is None else f"{avg:.{dec}f}"})
    return [(g, groups[g]) for g in order]
