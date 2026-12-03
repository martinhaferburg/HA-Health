"""Anbindung an Paperless-ngx: Ordnung anlegen, Gesundheitsdokumente abholen, KI-Kurzfassung."""
import json
import logging
import threading
from datetime import datetime, timezone

import httpx

from . import ai, db

log = logging.getLogger("paperless")
DEFAULT_URL = "http://ca5234a0-paperless-ngx"
TAG = "Gesundheit"
DOC_TYPES = ["Befund", "Arztbrief", "Laborwerte", "Rezept", "Überweisung", "Rechnung",
             "AU-Bescheinigung", "Impfnachweis", "Krankenkasse"]
STATUS = {"running": False, "msg": ""}
_lock = threading.Lock()


def migrate():
    with db.connect() as con:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(documents)")}
        for c, t in (("paperless_id", "INTEGER"), ("correspondent", "TEXT"), ("doc_type", "TEXT"),
                     ("content", "TEXT"), ("summary", "TEXT"), ("modified", "TEXT")):
            if c not in cols:
                con.execute(f"ALTER TABLE documents ADD COLUMN {c} {t}")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_doc_pl ON documents(paperless_id)")


def url():
    return (db.get_setting("paperless_url", "") or DEFAULT_URL).rstrip("/")


def token():
    return db.get_setting("paperless_token", "")


def configured():
    return bool(token())


def _client():
    return httpx.Client(base_url=url(), timeout=60,
                        headers={"Authorization": f"Token {token()}", "Accept": "application/json; version=9"})


def connect(base, username, password):
    """Holt mit Benutzername/Passwort einmalig einen API-Token. Das Passwort wird nicht gespeichert."""
    base = (base or DEFAULT_URL).rstrip("/")
    r = httpx.post(base + "/api/token/", data={"username": username, "password": password}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Anmeldung fehlgeschlagen (HTTP {r.status_code}): {r.text[:200]}")
    db.set_setting("paperless_url", base)
    db.set_setting("paperless_token", r.json()["token"])


def set_token(base, tok):
    base = (base or DEFAULT_URL).rstrip("/")
    r = httpx.get(base + "/api/tags/?page_size=1", headers={"Authorization": f"Token {tok}"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Token wird nicht akzeptiert (HTTP {r.status_code})")
    db.set_setting("paperless_url", base)
    db.set_setting("paperless_token", tok)


def disconnect():
    db.set_setting("paperless_token", "")


def _all(c, path):
    out, nxt = [], path + ("&" if "?" in path else "?") + "page_size=100"
    while nxt:
        r = c.get(nxt)
        r.raise_for_status()
        j = r.json()
        out += j.get("results", [])
        nxt = j.get("next")
        if nxt and nxt.startswith("http"):
            nxt = nxt[nxt.index("/api/"):]
    return out


def _ensure(c, kind, name, extra=None):
    existing = {x["name"].lower(): x for x in _all(c, f"/api/{kind}/")}
    if name.lower() in existing:
        return existing[name.lower()]["id"], False
    body = {"name": name, "matching_algorithm": 6, "match": ""}
    body.update(extra or {})
    r = c.post(f"/api/{kind}/", json=body)
    r.raise_for_status()
    return r.json()["id"], True


def setup():
    """Legt Tag, Dokumenttypen und Korrespondenten (aus den Ärzten der Akte) an. Vorhandenes bleibt."""
    created = []
    with _client() as c:
        _, new = _ensure(c, "tags", TAG, {"color": "#3fb68b"})
        if new:
            created.append(f"Tag {TAG}")
        for t in DOC_TYPES:
            if _ensure(c, "document_types", t)[1]:
                created.append(f"Typ {t}")
        names = {d["name"].strip() for d in db.q("SELECT name FROM doctors WHERE name IS NOT NULL AND name<>''")}
        for n in sorted(names):
            if _ensure(c, "correspondents", n)[1]:
                created.append(f"Korrespondent {n}")
    return created


def _summarize(doc):
    if not ai.enabled() or not (doc.get("content") or "").strip():
        return None
    prompt = (
        "Fasse dieses medizinische Dokument für meine persönliche Gesundheitsakte zusammen. "
        "Höchstens 6 Zeilen: Art des Dokuments, Datum, Praxis/Arzt, Diagnosen, wichtige Messwerte "
        "mit Einheit und Referenzbereich (auffällige markieren), Empfehlungen/nächste Schritte. "
        "Nichts erfinden; wenn etwas unleserlich ist, sag das.\n\n"
        f"Titel: {doc.get('title')}\nDatum: {doc.get('created')}\n\nOCR-Text:\n{doc['content'][:12000]}"
    )
    try:
        return ai.ask_claude(prompt, max_tokens=700).strip()
    except Exception as e:  # noqa: BLE001
        log.warning("Zusammenfassung fehlgeschlagen: %s", e)
        return None


def sync(resummarize=False):
    """Holt alle Dokumente mit Tag „Gesundheit“ und legt sie in der Akte ab (nur Metadaten + Text)."""
    if not configured():
        return {"neu": 0, "aktualisiert": 0, "hinweis": "nicht verbunden"}
    if not _lock.acquire(blocking=False):
        return {"neu": 0, "aktualisiert": 0, "hinweis": "läuft bereits"}
    STATUS.update(running=True, msg="Hole Dokumente …")
    new = upd = 0
    try:
        with _client() as c:
            corr = {x["id"]: x["name"] for x in _all(c, "/api/correspondents/")}
            types = {x["id"]: x["name"] for x in _all(c, "/api/document_types/")}
            docs = _all(c, f"/api/documents/?tags__name__iexact={TAG}&ordering=-created")
        seen = set()
        for d in docs:
            seen.add(d["id"])
            row = db.one("SELECT id, modified, summary FROM documents WHERE paperless_id=?", (d["id"],))
            vals = dict(date=(d.get("created") or "")[:10], title=d.get("title") or "Dokument",
                        correspondent=corr.get(d.get("correspondent")), doc_type=types.get(d.get("document_type")),
                        content=d.get("content") or "", modified=d.get("modified"),
                        filename=d.get("original_file_name") or f"paperless-{d['id']}.pdf")
            changed = not row or row["modified"] != vals["modified"]
            summary = row["summary"] if row else None
            if changed or resummarize or (row and not summary):
                STATUS["msg"] = f"Werte aus: {vals['title']}"
                summary = _summarize({**vals, "created": vals["date"]}) or summary
            if not row:
                db.exe("INSERT INTO documents(date,title,filename,paperless_id,correspondent,doc_type,content,summary,modified)"
                       " VALUES (?,?,?,?,?,?,?,?,?)",
                       (vals["date"], vals["title"], vals["filename"], d["id"], vals["correspondent"], vals["doc_type"],
                        vals["content"], summary, vals["modified"]))
                new += 1
            elif changed or summary != row["summary"]:
                db.exe("UPDATE documents SET extracted=0 WHERE paperless_id=? AND ?", (d["id"], 1 if changed else 0))
                db.exe("UPDATE documents SET date=?,title=?,filename=?,correspondent=?,doc_type=?,content=?,summary=?,modified=?"
                       " WHERE paperless_id=?",
                       (vals["date"], vals["title"], vals["filename"], vals["correspondent"], vals["doc_type"],
                        vals["content"], summary, vals["modified"], d["id"]))
                upd += 1
        # Tag in Paperless entfernt oder Dokument gelöscht → aus der Akte nehmen
        for r in db.q("SELECT id, paperless_id FROM documents WHERE paperless_id IS NOT NULL"):
            if r["paperless_id"] not in seen:
                db.exe("DELETE FROM documents WHERE id=?", (r["id"],))
        STATUS["msg"] = "Lese Laborwerte, Diagnosen und Medikamente aus …"
        from . import labs
        labs.extract_pending()
        res = {"neu": new, "aktualisiert": upd, "gesamt": len(docs)}
        db.set_setting("paperless_last_sync", json.dumps({**res, "at": datetime.now(timezone.utc).isoformat()}))
        STATUS["msg"] = f"Fertig: {new} neu, {upd} aktualisiert"
        return res
    except Exception as e:  # noqa: BLE001
        STATUS["msg"] = f"Fehler: {e}"
        log.warning("Paperless-Sync fehlgeschlagen: %s", e)
        raise
    finally:
        STATUS["running"] = False
        _lock.release()


def sync_async(resummarize=False):
    threading.Thread(target=lambda: _safe(resummarize), daemon=True).start()


def _safe(resummarize=False):
    try:
        sync(resummarize)
    except Exception:  # noqa: BLE001
        pass


def last_sync():
    s = db.get_setting("paperless_last_sync", "")
    return json.loads(s) if s else None


def download(pid):
    with _client() as c:
        r = c.get(f"/api/documents/{pid}/download/")
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "application/pdf")


def web_link(pid):
    return f"http://homeassistant.hound-degree.ts.net:8010/documents/{pid}/details"
