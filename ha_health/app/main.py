"""HA Health – persönlicher Gesundheitsassistent."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import markdown as md
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from fastapi.responses import Response

from . import aerzte, updater, ai, api, berater, checks, db, ha, importers, labs, paperless, dash

BASE = Path(__file__).parent
APP_PIN = os.environ.get("APP_PIN", "")
COOKIE = "hah_session"
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "30"))

app = FastAPI(title="HA Health", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
app.include_router(api.router)
templates = Jinja2Templates(directory=BASE / "templates")
templates.env.filters["md"] = lambda t: md.markdown(t or "", extensions=["tables", "sane_lists", "nl2br"])
templates.env.filters["de_date"] = lambda d: (f"{d[8:10]}.{d[5:7]}.{d[:4]}" if d and len(d) >= 10 else (d or ""))


# ------------------------------------------------------------------ Sicherheit
def _secret():
    p = db.DATA_DIR / "secret.key"
    if not p.exists():
        p.write_text(secrets.token_hex(32))
    return p.read_text().strip().encode()


def _sign(exp: int) -> str:
    return f"{exp}.{hmac.new(_secret(), str(exp).encode(), hashlib.sha256).hexdigest()}"


def _valid(token: str) -> bool:
    try:
        exp, sig = token.split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, _sign(int(exp)).split(".", 1)[1])
    except Exception:  # noqa: BLE001
        return False


FAILS: dict[str, dict] = {}   # je Client-IP: {"count", "until"}


@app.middleware("http")
async def auth(request: Request, call_next):
    p = request.url.path
    if p.startswith("/static") or p in ("/login", "/health", "/manifest.json"):
        return await call_next(request)
    if p.endswith("kalender.ics") and hmac.compare_digest(request.query_params.get("k", ""), checks.ics_token()):
        return await call_next(request)
    if p.startswith("/api/v1") or p == "/app/login":
        if not api.check_token(request):
            return JSONResponse({"error": "Token ungültig"}, 401)
        return await call_next(request)
    if not _valid(request.cookies.get(COOKIE, "")):
        return RedirectResponse("/login", 303)
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
def login(request: Request, pin: str = Form(...)):
    now = time.time()
    for k in [k for k, v in FAILS.items() if v["until"] < now and v["count"] == 0]:
        del FAILS[k]
    client = request.client.host if request.client else "?"
    st = FAILS.setdefault(client, {"count": 0, "until": 0.0})
    if st["until"] > now:
        return templates.TemplateResponse(request, "login.html", {
            "error": f"Zu viele Fehlversuche – bitte {int((st['until'] - now) / 60) + 1} Min. warten."}, status_code=429)
    if not APP_PIN or not hmac.compare_digest(pin.strip(), APP_PIN):
        st["count"] += 1
        if st["count"] >= 5:
            st["until"], st["count"] = now + 15 * 60, 0
        time.sleep(1)
        return templates.TemplateResponse(request, "login.html", {"error": "PIN falsch."}, status_code=401)
    FAILS.pop(client, None)
    resp = RedirectResponse("/", 303)
    resp.set_cookie(COOKIE, _sign(int(now) + SESSION_DAYS * 86400), max_age=SESSION_DAYS * 86400,
                    httponly=True, secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.get("/app/login")
def app_login(request: Request):
    """Die iPhone-App öffnet die Weboberfläche mit ihrem Token und bekommt eine Sitzung."""
    nxt = request.query_params.get("next", "/")
    safe = nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and "\n" not in nxt and "\r" not in nxt
    resp = RedirectResponse(nxt if safe else "/", 303)
    resp.set_cookie(COOKIE, _sign(int(time.time()) + 365 * 86400), max_age=365 * 86400,
                    httponly=True, secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", 303)
    resp.delete_cookie(COOKIE)
    return resp


def render(request, name, **ctx):
    ctx.setdefault("nav", name.split(".")[0])
    ctx["ai_enabled"] = ai.enabled()
    ctx["ics_k"] = checks.ics_token()
    ctx["ha_enabled"] = ha.enabled()
    return templates.TemplateResponse(request, name, ctx)


# ------------------------------------------------------------------ Hintergrund
def _background():
    while True:
        try:
            ha.archive_sensors()
            ha.sync_calendar_appointments()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3 * 3600)


def _brush_loop():
    time.sleep(120)
    while True:
        try:
            ha.cleanup_weight()
            ha.archive_brush()
            ha.archive_scale()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(15 * 60)


def _paperless_loop():
    time.sleep(60)
    while True:
        paperless._safe()
        time.sleep(30 * 60)


def _checks_loop():
    time.sleep(120)
    while True:
        try:
            checks.run_due_checks()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3600)


@app.on_event("startup")
def startup():
    try:
        db.init_db(); paperless.migrate(); aerzte.import_doctolib(); aerzte.scan()
    except Exception as e:  # noqa: BLE001
        print("Ärzte-Abgleich:", e)
    db.init_db()
    paperless.migrate()
    labs.migrate()
    checks.migrate()
    threading.Thread(target=_background, daemon=True).start()
    threading.Thread(target=_checks_loop, daemon=True).start()
    threading.Thread(target=_paperless_loop, daemon=True).start()
    threading.Thread(target=_brush_loop, daemon=True).start()
    threading.Thread(target=_update_loop, daemon=True).start()


# ------------------------------------------------------------------ Dashboard
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    today = date.today().isoformat()
    upcoming = db.q("SELECT * FROM appointments WHERE date>=? AND status<>'abgesagt' ORDER BY date, time LIMIT 6", (today,))
    tasks = db.q("SELECT * FROM tasks WHERE done=0 ORDER BY CASE WHEN due IS NULL OR due='' THEN 1 ELSE 0 END, due LIMIT 8")
    rows, bp = ai.vitals_summary()
    return render(request, "dashboard.html", tiles=dash.tiles(), last_error=db.get_setting("last_error", ""), upcoming=upcoming, tasks=tasks,
                  vitals=rows, bp=bp, due=ai.due_items(), today=today)


# ------------------------------------------------------------------ Messwerte
CHART_TYPES = {
    "gewicht": ("HKQuantityTypeIdentifierBodyMass", "Gewicht", "kg", 1),
    "ruhepuls": ("HKQuantityTypeIdentifierRestingHeartRate", "Ruhepuls", "bpm", 1),
    "hrv": ("HKQuantityTypeIdentifierHeartRateVariabilitySDNN", "HRV (SDNN)", "ms", 1),
    "koerperfett": ("HKQuantityTypeIdentifierBodyFatPercentage", "Körperfett", "%", 100),
    "spo2": ("HKQuantityTypeIdentifierOxygenSaturation", "Sauerstoffsättigung", "%", 100),
    "atemfrequenz": ("HKQuantityTypeIdentifierRespiratoryRate", "Atemfrequenz", "/min", 1),
    "vo2max": ("HKQuantityTypeIdentifierVO2Max", "VO2max", "ml/kg·min", 1),
    "temperatur": ("HKQuantityTypeIdentifierBodyTemperature", "Körpertemperatur", "°C", 1),
    "blutzucker": ("HKQuantityTypeIdentifierBloodGlucose", "Blutzucker", "mg/dl", 1),
    "schritte": ("HKQuantityTypeIdentifierStepCount", "Schritte", "pro Tag", 1),
}


for _k, (_t, _l, _u, _f) in dash.KEYS.items():
    CHART_TYPES.setdefault(_k, (_t, _l, _u, _f))


@app.get("/werte", response_class=HTMLResponse)
def values(request: Request, typ: str = "gewicht", tage: int = 365):
    t = CHART_TYPES.get(typ, CHART_TYPES["gewicht"])
    since = (datetime.utcnow() - timedelta(days=tage)).strftime("%Y-%m-%dT%H:%M:%SZ") if tage else "0"
    pts = db.q("SELECT substr(start_utc,1,10) d, AVG(value)*? v FROM vitals WHERE type=? AND start_utc>=? "
               "GROUP BY d ORDER BY d", (t[3], t[0], since))
    bp = db.q("SELECT * FROM blood_pressure ORDER BY start_utc DESC LIMIT 30")
    recent = db.q("SELECT * FROM vitals WHERE source='manuell' ORDER BY start_utc DESC LIMIT 20")
    return render(request, "values.html", types=CHART_TYPES, typ=typ, tage=tage, t=t,
                  labels=json.dumps([p["d"] for p in pts]), data=json.dumps([round(p["v"], 2) for p in pts]),
                  bp=bp, recent=recent, count=len(pts))


@app.post("/werte")
def add_value(typ: str = Form(...), value: str = Form(""), when: str = Form(""),
              systolic: str = Form(""), diastolic: str = Form(""), pulse: str = Form(""), note: str = Form("")):
    ts = (datetime.fromisoformat(when) if when else datetime.now()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if typ == "blutdruck":
        db.exe("INSERT OR IGNORE INTO blood_pressure(start_utc,systolic,diastolic,pulse,unit,source,note) VALUES (?,?,?,?,?,?,?)",
               (ts, float(systolic), float(diastolic), float(pulse) if pulse else None, "mmHg", "manuell", note))
    else:
        t = CHART_TYPES[typ]
        db.exe("INSERT OR IGNORE INTO vitals(type,label,value,unit,start_utc,end_utc,source) VALUES (?,?,?,?,?,?,?)",
               (t[0], t[1], float(value.replace(",", ".")) / t[3], t[2], ts, ts, "manuell"))
    return RedirectResponse(f"/werte?typ={typ if typ != 'blutdruck' else 'gewicht'}", 303)


@app.post("/werte/{vid}/loeschen")
def delete_value(vid: int):
    db.exe("DELETE FROM vitals WHERE id=? AND source='manuell'", (vid,))
    return RedirectResponse("/werte", 303)


# ------------------------------------------------------------------ Termine
APPT_FIELDS = ["date", "time", "title", "doctor", "specialty", "location", "reason", "questions",
               "protocol", "findings", "next_steps", "status"]


@app.get("/termine", response_class=HTMLResponse)
def appointments(request: Request, alle: int = 0):
    err = None
    try:
        ha.sync_calendar_appointments()
        cal = ha.calendar_events(days_back=0, days_ahead=60)
    except Exception as e:  # noqa: BLE001
        cal, err = [], str(e)
    today = date.today().isoformat()
    upcoming = db.q("SELECT * FROM appointments WHERE date>=? ORDER BY date, time", (today,))
    past = db.q("SELECT * FROM appointments WHERE date<? ORDER BY date DESC" + ("" if alle else " LIMIT 30"), (today,))
    return render(request, "appointments.html", cal=cal, upcoming=upcoming, past=past, err=err,
                  doctors=db.q("SELECT name FROM doctors ORDER BY name"))


@app.get("/termine/neu", response_class=HTMLResponse)
def appointment_new(request: Request, date_: str = "", title: str = "", time_: str = "", location: str = ""):
    a = {k: "" for k in APPT_FIELDS} | {"id": None, "date": date_ or date.today().isoformat(), "title": title,
                                        "time": time_, "location": location, "status": "geplant"}
    return render(request, "appointment_edit.html", a=a, doctors=db.q("SELECT * FROM doctors ORDER BY name"))


@app.get("/termine/{aid}", response_class=HTMLResponse)
def appointment_detail(request: Request, aid: int):
    a = db.one("SELECT * FROM appointments WHERE id=?", (aid,))
    if not a:
        return RedirectResponse("/termine", 303)
    tasks = db.q("SELECT * FROM tasks WHERE appointment_id=? ORDER BY done, due", (aid,))
    docs = db.q("SELECT * FROM documents WHERE appointment_id=? ORDER BY date DESC", (aid,))
    reports = db.q("SELECT id, created_at, kind, title FROM reports WHERE appointment_id=? ORDER BY id DESC", (aid,))
    prev = db.q("SELECT id, date, title, findings FROM appointments WHERE id<>? AND date<? AND "
                "((doctor<>'' AND doctor=?) OR (specialty<>'' AND specialty=?)) ORDER BY date DESC LIMIT 5",
                (aid, a["date"], a["doctor"] or "#", a["specialty"] or "#"))
    return render(request, "appointment_detail.html", a=a, tasks=tasks, docs=docs, reports=reports, prev=prev)


@app.get("/termine/{aid}/bearbeiten", response_class=HTMLResponse)
def appointment_edit(request: Request, aid: int):
    a = db.one("SELECT * FROM appointments WHERE id=?", (aid,))
    return render(request, "appointment_edit.html", a=a, doctors=db.q("SELECT * FROM doctors ORDER BY name"))


@app.post("/termine/speichern")
async def appointment_save(request: Request):
    f = await request.form()
    vals = [str(f.get(k, "")).strip() for k in APPT_FIELDS]
    aid = f.get("id")
    if aid:
        db.exe(f"UPDATE appointments SET {', '.join(k + '=?' for k in APPT_FIELDS)} WHERE id=?", (*vals, int(aid)))
    else:
        aid = db.exe(f"INSERT INTO appointments({', '.join(APPT_FIELDS)}) VALUES ({', '.join('?' * len(APPT_FIELDS))})", vals)
    return RedirectResponse(f"/termine/{aid}", 303)


@app.post("/termine/{aid}/loeschen")
def appointment_delete(aid: int):
    a = db.one("SELECT calendar_uid FROM appointments WHERE id=?", (aid,))
    if a and a["calendar_uid"]:  # Kalendertermin nicht neu anlegen lassen
        db.exe("UPDATE appointments SET status='abgesagt' WHERE id=?", (aid,))
    else:
        db.exe("DELETE FROM appointments WHERE id=?", (aid,))
    return RedirectResponse("/termine", 303)


@app.post("/termine/{aid}/ki/{mode}")
def appointment_ai(aid: int, mode: str):
    a = db.one("SELECT * FROM appointments WHERE id=?", (aid,))
    try:
        if mode == "vorbereitung":
            text = ai.briefing(a)
            db.exe("UPDATE appointments SET briefing=? WHERE id=?", (text, aid))
            db.exe("INSERT INTO reports(kind,title,content,appointment_id) VALUES (?,?,?,?)",
                   ("Vorbereitung", f"Vorbereitung: {a['title']} ({a['date']})", text, aid))
        else:
            text = ai.followup(a)
            rid = db.exe("INSERT INTO reports(kind,title,content,appointment_id) VALUES (?,?,?,?)",
                         ("Auswertung", f"Auswertung: {a['title']} ({a['date']})", text, aid))
            for title, due in ai.extract_tasks(text):
                db.exe("INSERT INTO tasks(title,due,appointment_id,notes) VALUES (?,?,?,?)",
                       (title, due, aid, f"Vorschlag aus Bericht #{rid}"))
    except Exception as e:  # noqa: BLE001
        checks._err(f"Gesamtbericht: {e}")
        return HTMLResponse(f"<p>KI-Auswertung fehlgeschlagen: {e}</p><p><a href='/termine/{aid}'>Zurück</a></p>", 500)
    return RedirectResponse(f"/termine/{aid}", 303)


@app.get("/termine/{aid}/druck", response_class=HTMLResponse)
def appointment_print(request: Request, aid: int):
    a = db.one("SELECT * FROM appointments WHERE id=?", (aid,))
    tasks = db.q("SELECT * FROM tasks WHERE appointment_id=? ORDER BY done, due", (aid,))
    return templates.TemplateResponse(request, "print_appointment.html",
                                      {"a": a, "tasks": tasks, "akte": ai.health_record_markdown(a),
                                       "now": datetime.now().strftime("%d.%m.%Y %H:%M")})


# ------------------------------------------------------------------ Aufgaben
@app.post("/aufgaben/neu")
def task_add(title: str = Form(...), due: str = Form(""), appointment_id: str = Form(""), back: str = Form("/")):
    db.exe("INSERT INTO tasks(title,due,appointment_id) VALUES (?,?,?)", (title, due or None, appointment_id or None))
    return RedirectResponse(back, 303)


@app.post("/aufgaben/{tid}/toggle")
def task_toggle(tid: int, back: str = Form("/")):
    db.exe("UPDATE tasks SET done=1-done WHERE id=?", (tid,))
    return RedirectResponse(back, 303)


@app.post("/aufgaben/{tid}/loeschen")
def task_delete(tid: int, back: str = Form("/")):
    db.exe("DELETE FROM tasks WHERE id=?", (tid,))
    return RedirectResponse(back, 303)


# ------------------------------------------------------------------ Akte (generische Listen)
ENTITIES = {
    "diagnosen": ("diagnoses", "Diagnosen & Erkrankungen", [
        ("name", "Diagnose", "text"), ("icd", "ICD-10", "text"),
        ("status", "Status", ["aktiv", "Verdacht", "chronisch", "abgeheilt"]), ("since", "Seit", "date"),
        ("until", "Bis", "date"), ("doctor", "Arzt", "text"), ("notes", "Notizen", "area")], "since DESC"),
    "medikamente": ("medications", "Medikamente", [
        ("name", "Präparat", "text"), ("substance", "Wirkstoff", "text"), ("dose", "Dosis", "text"),
        ("schedule", "Einnahme (z. B. 1-0-0)", "text"), ("since", "Seit", "date"), ("until", "Abgesetzt", "date"),
        ("reason", "Wofür", "text"), ("doctor", "Verordnet von", "text"), ("notes", "Notizen", "area")], "since DESC"),
    "allergien": ("allergies", "Allergien & Unverträglichkeiten", [
        ("name", "Auslöser", "text"), ("reaction", "Reaktion", "text"),
        ("severity", "Schwere", ["leicht", "mittel", "schwer"]), ("notes", "Notizen", "area")], "name"),
    "impfungen": ("vaccinations", "Impfungen", [
        ("date", "Datum", "date"), ("vaccine", "Impfstoff", "text"), ("diseases", "Gegen", "text"),
        ("batch", "Charge", "text"), ("doctor", "Arzt", "text"), ("practice", "Praxis", "text")], "date DESC"),
    "aerzte": ("doctors", "Ärzte & Praxen", [
        ("name", "Name", "text"), ("specialty", "Fachrichtung", "text"), ("practice", "Praxis", "text"),
        ("address", "Adresse", "text"), ("phone", "Telefon", "text"), ("notes", "Notizen", "area")], "name"),
    "tagebuch": ("symptoms", "Symptom-Tagebuch", [
        ("date", "Datum", "date"), ("symptom", "Symptom", "text"), ("severity", "Stärke (0–10)", "number"),
        ("duration", "Dauer", "text"), ("notes", "Notizen", "area")], "date DESC"),
    "aufgaben": ("tasks", "Aufgaben / nächste Schritte", [
        ("title", "Aufgabe", "text"), ("due", "Fällig", "date"), ("notes", "Notizen", "area")], "done, due"),
}


def _update_loop():
    while True:
        time.sleep(600)
        try:
            msg = updater.stage()
        except Exception as e:  # noqa: BLE001
            msg = f"GitHub-Update fehlgeschlagen: {e}"
        db.set_setting("update_msg", msg)
        if "bereitgestellt" in msg:
            checks.notify("HA Health Update", msg, "/einstellungen")
        time.sleep(6 * 3600)


@app.post("/einstellungen/update")
def update_now():
    try:
        msg = updater.stage()
    except Exception as e:  # noqa: BLE001
        msg = f"GitHub-Update fehlgeschlagen: {e}"
    db.set_setting("update_msg", msg)
    return RedirectResponse("/einstellungen#update", 303)


@app.post("/aerzte/aus-daten")
def doctors_scan():
    created, _ = aerzte.scan()
    db.set_setting("scan_msg", f"{len(created)} Ärzte angelegt: " + ", ".join(created) if created else "Nichts Neues gefunden.")
    return RedirectResponse("/akte/aerzte", 303)


@app.get("/backup.db")
def backup_db():
    import sqlite3, tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    src = sqlite3.connect(db.DB_PATH); dst = sqlite3.connect(tmp.name); src.backup(dst); dst.close(); src.close()
    return FileResponse(tmp.name, filename=f"ha_health_{date.today():%Y%m%d}.db", media_type="application/octet-stream")


@app.post("/fehler/ok")
def error_ack():
    db.set_setting("last_error", "")
    return RedirectResponse("/", 303)


@app.get("/pruefung", response_class=HTMLResponse)
def audit_page(request: Request):
    return render(request, "pruefung.html", items=aerzte.audit(), msg=db.get_setting("scan_msg", ""))


def _entity(ent: str):
    if ent not in ENTITIES:
        raise HTTPException(404, "Unbekannter Bereich.")
    return ENTITIES[ent]


@app.get("/akte", response_class=HTMLResponse)
def record(request: Request):
    counts = {k: db.one(f"SELECT COUNT(*) n FROM {v[0]}")["n"] for k, v in ENTITIES.items()}
    return render(request, "record.html", entities=ENTITIES, counts=counts,
                  vacc=ai.vaccination_status(), due=ai.due_items())


@app.get("/akte/{ent}", response_class=HTMLResponse)
def entity_list(request: Request, ent: str):
    table, title, fields, order = _entity(ent)
    rows = db.q(f"SELECT * FROM {table} ORDER BY {order}")
    return render(request, "crud_list.html", ent=ent, title=title, fields=fields, rows=rows, nav="akte")


@app.get("/akte/{ent}/neu", response_class=HTMLResponse)
def entity_new(request: Request, ent: str):
    return entity_form(request, ent, None)


@app.get("/akte/{ent}/{rid}", response_class=HTMLResponse)
def entity_form(request: Request, ent: str, rid: int | None = None):
    table, title, fields, _ = _entity(ent)
    row = db.one(f"SELECT * FROM {table} WHERE id=?", (rid,)) if rid else {"id": None}
    if not rid and ent == "tagebuch":
        row["date"] = date.today().isoformat()
    return render(request, "crud_form.html", ent=ent, title=title, fields=fields, row=row, nav="akte")


@app.post("/akte/{ent}/speichern")
async def entity_save(request: Request, ent: str):
    table, _, fields, _ = _entity(ent)
    f = await request.form()
    keys = [k for k, _, _ in fields]
    vals = [(str(f.get(k, "")).strip() or None) for k in keys]
    if f.get("id"):
        db.exe(f"UPDATE {table} SET {', '.join(k + '=?' for k in keys)} WHERE id=?", (*vals, int(f["id"])))
    else:
        db.exe(f"INSERT INTO {table}({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})", vals)
    return RedirectResponse(f"/akte/{ent}", 303)


@app.post("/akte/{ent}/{rid}/loeschen")
def entity_delete(ent: str, rid: int):
    db.exe(f"DELETE FROM {_entity(ent)[0]} WHERE id=?", (rid,))
    return RedirectResponse(f"/akte/{ent}", 303)


# ------------------------------------------------------------------ Dokumente
@app.post("/dokumente/hochladen")
async def doc_upload(file: UploadFile = File(...), title: str = Form(""), appointment_id: str = Form(""),
                     back: str = Form("/akte")):
    fname = file.filename or "dokument"
    stored = f"{secrets.token_hex(8)}_{Path(fname).name}"
    await api.save_upload(file, db.DATA_DIR / "docs" / stored, api.MAX_DOC_BYTES)
    db.exe("INSERT INTO documents(date,title,filename,stored_name,appointment_id) VALUES (?,?,?,?,?)",
           (date.today().isoformat(), title or fname, fname, stored, appointment_id or None))
    return RedirectResponse(back, 303)


@app.get("/dokumente", response_class=HTMLResponse)
def documents_page(request: Request):
    docs = db.q("SELECT d.*, a.title AS appt_title, a.date AS appt_date FROM documents d "
                "LEFT JOIN appointments a ON a.id=d.appointment_id ORDER BY d.id DESC")
    appts = db.q("SELECT id, date, title FROM appointments ORDER BY date DESC LIMIT 60")
    return render(request, "documents.html", docs=docs, appts=appts)


@app.post("/dokumente/{did}/zuordnen")
def doc_assign(did: int, appointment_id: str = Form(""), title: str = Form("")):
    db.exe("UPDATE documents SET appointment_id=?, title=COALESCE(NULLIF(?,''),title) WHERE id=?",
           (appointment_id or None, title, did))
    return RedirectResponse("/dokumente", 303)


@app.post("/dokumente/{did}/loeschen")
def doc_delete(did: int):
    d = db.one("SELECT stored_name FROM documents WHERE id=?", (did,))
    if d:
        (db.DATA_DIR / "docs" / d["stored_name"]).unlink(missing_ok=True)
        db.exe("DELETE FROM documents WHERE id=?", (did,))
    return RedirectResponse("/dokumente", 303)


@app.get("/dokumente/{did}")
def doc_get(did: int):
    d = db.one("SELECT * FROM documents WHERE id=?", (did,))
    if d and d.get("paperless_id"):
        from fastapi.responses import Response
        data, ctype = paperless.download(d["paperless_id"])
        return Response(data, media_type=ctype, headers={"Content-Disposition": f'inline; filename="{d["filename"]}"'})
    return FileResponse(db.DATA_DIR / "docs" / d["stored_name"], filename=d["filename"])


# ------------------------------------------------------------------ Labor
@app.get("/labor", response_class=HTMLResponse)
def labor(request: Request):
    sug_labs, sug_other = labs.open_suggestions()
    panels = labs.panels_view()
    series = {i["key"]: {"x": [h["date"] for h in i["hist"]], "y": [h["value"] for h in i["hist"]], "lo": i["lo"], "hi": i["hi"]}
              for p in panels for i in p["items"] if len([h for h in i["hist"] if h["value"] is not None]) >= 2}
    return render(request, "labor.html", panels=panels, series=json.dumps(series), sug_labs=sug_labs, sug_other=sug_other,
                  params=labs.param_options(), today=date.today().isoformat(), nav="labor")


@app.post("/labor/neu")
def labor_new(date_: str = Form(..., alias="date"), param: str = Form(""), name: str = Form(""), value: str = Form(...),
              unit: str = Form(""), ref_low: str = Form(""), ref_high: str = Form(""), note: str = Form("")):
    labs.add(date_, name.strip() or param, value, unit.strip() or None, ref_low or None, ref_high or None, note=note or None)
    return RedirectResponse("/labor", 303)


@app.post("/labor/{lid}/loeschen")
def labor_del(lid: int):
    db.exe("DELETE FROM lab_results WHERE id=?", (lid,))
    return RedirectResponse("/labor", 303)


@app.post("/labor/wert/{lid}/{act}")
def labor_sug(lid: int, act: str):
    if act == "ok":
        db.exe("UPDATE lab_results SET status='ok' WHERE id=?", (lid,))
    else:
        db.exe("DELETE FROM lab_results WHERE id=? AND status='vorschlag'", (lid,))
    return RedirectResponse("/labor#vorschlaege", 303)


@app.post("/labor/vorschlag/{sid}/{act}")
def labor_sug_other(sid: int, act: str):
    if act == "ok":
        labs.accept_suggestion(sid)
    else:
        db.exe("UPDATE suggestions SET status='verworfen' WHERE id=?", (sid,))
    return RedirectResponse("/labor#vorschlaege", 303)


@app.post("/labor/alle-uebernehmen")
def labor_accept_all():
    db.exe("UPDATE lab_results SET status='ok' WHERE status='vorschlag'")
    return RedirectResponse("/labor#vorschlaege", 303)


@app.post("/labor/auswerten")
def labor_review():
    try:
        text = checks.lab_review()
    except Exception as e:  # noqa: BLE001
        return HTMLResponse(f"<p>Auswertung fehlgeschlagen: {e}</p><p><a href='/labor'>Zurück</a></p>", 500)
    rid = db.exe("INSERT INTO reports(kind,title,content) VALUES (?,?,?)",
                 ("Laborauswertung", f"Laborauswertung {date.today():%d.%m.%Y}", text))
    return RedirectResponse(f"/berichte/{rid}", 303)


# ------------------------------------------------------------------ Gesundheitsberater
@app.get("/berater", response_class=HTMLResponse)
def berater_page(request: Request):
    return render(request, "berater.html", chat=berater.history(), nav="berater")


@app.post("/berater")
def berater_post(message: str = Form(...)):
    if message.strip():
        try:
            berater.ask(message.strip())
        except Exception as e:  # noqa: BLE001
            db.exe("INSERT INTO chat(role,content) VALUES ('assistant',?)", (f"⚠️ Fehler: {e}",))
    return RedirectResponse("/berater#ende", 303)


@app.post("/berater/leeren")
def berater_clear():
    db.exe("DELETE FROM chat")
    return RedirectResponse("/berater", 303)


# ------------------------------------------------------------------ Kalender-Export
@app.get("/termine/{aid}/kalender.ics")
def appointment_ics(aid: int):
    a = db.one("SELECT * FROM appointments WHERE id=?", (aid,))
    return Response(checks.ics([a]), media_type="text/calendar",
                    headers={"Content-Disposition": f'inline; filename="termin-{aid}.ics"'})


@app.get("/kalender.ics")
def calendar_feed():
    rows = db.q("SELECT * FROM appointments WHERE status<>'abgesagt' AND date>=? ORDER BY date",
                ((date.today() - timedelta(days=30)).isoformat(),))
    return Response(checks.ics(rows), media_type="text/calendar")


@app.post("/einstellungen/benachrichtigung")
def settings_notify(action: str = Form("save"), target: str = Form(""), enabled: str = Form("")):
    from urllib.parse import quote
    if action == "test":
        ok = checks.notify("HA Health", "Test: Benachrichtigungen funktionieren.", "/")
        msg = "Test gesendet." if ok else "Fehler: Benachrichtigung konnte nicht gesendet werden."
    else:
        db.set_setting("notify_target", (target.strip() or "mobile_app_iphone").replace("notify.", ""))
        db.set_setting("notify_enabled", "1" if enabled else "0")
        msg = "Gespeichert."
    return RedirectResponse("/einstellungen?pl=" + quote(msg) + "#push", 303)


@app.post("/dokumente/{did}/auswerten")
def doc_extract(did: int):
    db.exe("UPDATE documents SET extracted=0 WHERE id=?", (did,))
    threading.Thread(target=lambda: labs.extract(did), daemon=True).start()
    return RedirectResponse("/labor#vorschlaege", 303)


# ------------------------------------------------------------------ Import
@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    stats = {
        "Messwerte": db.one("SELECT COUNT(*) n FROM vitals")["n"],
        "Blutdruck": db.one("SELECT COUNT(*) n FROM blood_pressure")["n"],
        "Impfungen": db.one("SELECT COUNT(*) n FROM vaccinations")["n"],
        "Symptome": db.one("SELECT COUNT(*) n FROM symptoms")["n"],
        "Termine": db.one("SELECT COUNT(*) n FROM appointments")["n"],
    }
    return render(request, "import.html", status=importers.STATUS, stats=stats)


@app.post("/import")
async def import_upload(file: UploadFile = File(...)):
    if importers.STATUS["running"]:
        return JSONResponse({"error": "Es läuft schon ein Import."}, 409)
    fname = file.filename or "import"
    dest = db.DATA_DIR / "uploads" / f"{secrets.token_hex(6)}_{Path(fname).name}"
    try:
        head = await api.save_upload(file, dest, api.MAX_IMPORT_BYTES, 4 << 20)
    except HTTPException as e:
        return JSONResponse({"error": e.detail}, e.status_code)
    try:
        kind = importers.detect_kind(fname, head)
    except ValueError as e:
        dest.unlink(missing_ok=True)
        return JSONResponse({"error": str(e)}, 400)
    importers.run_import(dest, kind)
    return JSONResponse({"ok": True, "kind": kind})


@app.get("/import/status")
def import_status():
    return importers.STATUS


@app.post("/import/ha-sync")
def ha_sync():
    n = ha.archive_sensors()
    c = ha.sync_calendar_appointments()
    importers._log(f"Home Assistant: {n} neue Messwerte, {c} neue Termine aus dem Kalender")
    return RedirectResponse("/import", 303)


@app.get("/export/db")
def export_db():
    return FileResponse(db.DB_PATH, filename=f"ha_health_{date.today()}.db")


# ------------------------------------------------------------------ Berichte
@app.get("/berichte", response_class=HTMLResponse)
def reports(request: Request):
    return render(request, "reports.html",
                  reports=db.q("SELECT id, created_at, kind, title FROM reports ORDER BY id DESC"))


@app.post("/berichte/gesamt")
def report_overview():
    try:
        text = ai.overview()
    except Exception as e:  # noqa: BLE001
        return HTMLResponse(f"<p>KI-Auswertung fehlgeschlagen: {e}</p><p><a href='/berichte'>Zurück</a></p>", 500)
    rid = db.exe("INSERT INTO reports(kind,title,content) VALUES (?,?,?)",
                 ("Gesamtbericht", f"Gesamtbericht {date.today():%d.%m.%Y}", text))
    return RedirectResponse(f"/berichte/{rid}", 303)


@app.get("/berichte/akte", response_class=HTMLResponse)
def report_record(request: Request):
    return templates.TemplateResponse(request, "print_report.html", {
        "title": "Gesundheitsakte", "content": ai.health_record_markdown(),
        "now": datetime.now().strftime("%d.%m.%Y %H:%M")})


@app.get("/berichte/{rid}", response_class=HTMLResponse)
def report_view(request: Request, rid: int):
    r = db.one("SELECT * FROM reports WHERE id=?", (rid,))
    return templates.TemplateResponse(request, "print_report.html", {
        "title": r["title"], "content": r["content"], "rid": rid,
        "now": (r["created_at"] or "")[:16]})


@app.post("/berichte/monatscheck")
def report_monthly_now():
    try:
        rid = checks._save_report("Monatscheck", f"Gesundheits-Check {datetime.now():%m/%Y}", checks.monthly_check())
    except Exception as e:  # noqa: BLE001
        checks._err(f"Gesundheits-Check: {e}")
        return HTMLResponse(f"<p>Check fehlgeschlagen: {e}</p><p><a href='/berichte'>Zurück</a></p>", 500)
    return RedirectResponse(f"/berichte/{rid}", 303)


@app.post("/berichte/{rid}/loeschen")
def report_delete(rid: int):
    db.exe("DELETE FROM reports WHERE id=?", (rid,))
    return RedirectResponse("/berichte", 303)


# ------------------------------------------------------------------ Einstellungen
@app.get("/einstellungen", response_class=HTMLResponse)
def settings(request: Request):
    import segno
    tok = api.api_token()
    setup = json.dumps({"url": api.base_url(), "token": tok})
    qr = segno.make(setup, error="m").svg_inline(scale=4, dark="#e6edf3", light=None)
    return render(request, "settings.html", update_msg=db.get_setting("update_msg", ""), profile=db.get_setting("profile", ""),
                  api_token=tok, qr=qr, base_url=api.base_url(),
                  devices=db.q("SELECT * FROM app_devices ORDER BY last_seen DESC"),
                  hk_count=db.one("SELECT COUNT(*) n FROM hk_samples")["n"],
                  keywords=db.get_setting("calendar_keywords", ha.DEFAULT_KEYWORDS),
                  notify_target=checks.notify_target(), notify_enabled=db.get_setting("notify_enabled", "1") == "1",
                  ics_url=f"{checks.APP_URL}/kalender.ics?k={checks.ics_token()}",
                  pl_ok=paperless.configured(), pl_url=paperless.url(), pl_last=paperless.last_sync(),
                  pl_status=paperless.STATUS, pl_msg=request.query_params.get("pl", ""),
                  ha_status=ha.status(), model=ai.MODEL, calendar=ha.HA_CALENDAR, sensors=ha.HA_SENSORS)


@app.post("/einstellungen/app")
def settings_app(action: str = Form(...)):
    if action == "resync":
        db.set_setting("resync_token", secrets.token_hex(4))
    elif action == "newtoken":
        db.set_setting("api_token", secrets.token_urlsafe(32))
    return RedirectResponse("/einstellungen", 303)


@app.post("/einstellungen/paperless")
def settings_paperless(action: str = Form(...), url: str = Form(""), username: str = Form(""),
                       password: str = Form(""), token: str = Form("")):
    from urllib.parse import quote
    try:
        if action == "connect":
            if token.strip():
                paperless.set_token(url.strip(), token.strip())
            else:
                paperless.connect(url.strip(), username.strip(), password)
            created = paperless.setup()
            paperless.sync_async()
            msg = "Verbunden. Angelegt: " + (", ".join(created) if created else "nichts Neues") + ". Abgleich läuft."
        elif action == "setup":
            created = paperless.setup()
            msg = "Angelegt: " + (", ".join(created) if created else "alles war schon vorhanden")
        elif action == "sync":
            paperless.sync_async()
            msg = "Abgleich gestartet."
        elif action == "resummarize":
            paperless.sync_async(resummarize=True)
            msg = "Alle Dokumente werden neu ausgewertet."
        elif action == "disconnect":
            paperless.disconnect()
            msg = "Verbindung getrennt."
        else:
            msg = ""
    except Exception as e:  # noqa: BLE001
        msg = f"Fehler: {e}"
    return RedirectResponse("/einstellungen?pl=" + quote(msg) + "#paperless", 303)


@app.post("/einstellungen")
def settings_save(profile: str = Form(""), keywords: str = Form("")):
    db.set_setting("profile", profile.strip())
    db.set_setting("calendar_keywords", keywords.strip() or ha.DEFAULT_KEYWORDS)
    return RedirectResponse("/einstellungen", 303)
