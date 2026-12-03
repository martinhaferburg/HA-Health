"""SQLite-Datenbank von HA Health."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "ha_health.db"

SCHEMA = """
-- Messwerte (Apple Health, Home Assistant, manuell)
CREATE TABLE IF NOT EXISTS vitals (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    label TEXT,
    value REAL,
    unit TEXT,
    start_utc TEXT NOT NULL,
    end_utc TEXT,
    source TEXT,
    UNIQUE(type, start_utc, end_utc, value, source)
);
CREATE INDEX IF NOT EXISTS idx_vitals_type_time ON vitals(type, start_utc);

CREATE TABLE IF NOT EXISTS blood_pressure (
    id INTEGER PRIMARY KEY,
    start_utc TEXT NOT NULL,
    systolic REAL,
    diastolic REAL,
    pulse REAL,
    unit TEXT,
    source TEXT,
    note TEXT,
    UNIQUE(start_utc, source)
);

CREATE TABLE IF NOT EXISTS vaccinations (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    vaccine TEXT,
    diseases TEXT,
    batch TEXT,
    doctor TEXT,
    practice TEXT,
    source TEXT,
    UNIQUE(date, vaccine)
);

CREATE TABLE IF NOT EXISTS diagnoses (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    icd TEXT,
    status TEXT DEFAULT 'aktiv',
    since TEXT,
    until TEXT,
    doctor TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS medications (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    substance TEXT,
    dose TEXT,
    schedule TEXT,
    since TEXT,
    until TEXT,
    reason TEXT,
    doctor TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS allergies (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    reaction TEXT,
    severity TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS doctors (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    specialty TEXT,
    practice TEXT,
    address TEXT,
    phone TEXT,
    keywords TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    time TEXT,
    title TEXT,
    doctor TEXT,
    specialty TEXT,
    location TEXT,
    reason TEXT,
    questions TEXT,
    protocol TEXT,
    findings TEXT,
    next_steps TEXT,
    status TEXT DEFAULT 'geplant',
    calendar_uid TEXT UNIQUE,
    briefing TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS symptoms (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    symptom TEXT NOT NULL,
    severity INTEGER,
    duration TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    due TEXT,
    done INTEGER DEFAULT 0,
    appointment_id INTEGER,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    date TEXT,
    title TEXT,
    filename TEXT,
    stored_name TEXT,
    appointment_id INTEGER,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    kind TEXT,
    title TEXT,
    content TEXT,
    appointment_id INTEGER
);

-- Rohdaten aus der iPhone-App (HealthKit), eindeutig über Apple-UUID
CREATE TABLE IF NOT EXISTS hk_samples (
    uuid TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    kind TEXT,
    value REAL,
    value_text TEXT,
    unit TEXT,
    start_utc TEXT,
    end_utc TEXT,
    source TEXT,
    metadata TEXT,
    received_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_hk_type_time ON hk_samples(type, start_utc);

CREATE TABLE IF NOT EXISTS app_devices (
    id TEXT PRIMARY KEY,
    name TEXT,
    app_version TEXT,
    last_seen TEXT,
    last_batch INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "docs").mkdir(exist_ok=True)
    (DATA_DIR / "uploads").mkdir(exist_ok=True)
    with connect() as con:
        con.executescript(SCHEMA)


@contextmanager
def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def q(sql, params=()):
    with connect() as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def one(sql, params=()):
    rows = q(sql, params)
    return rows[0] if rows else None


def exe(sql, params=()):
    with connect() as con:
        cur = con.execute(sql, params)
        return cur.lastrowid


def exe_count(sql, params=()):
    with connect() as con:
        return con.execute(sql, params).rowcount


def get_setting(key, default=""):
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r and r["value"] is not None else default


def set_setting(key, value):
    exe("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value))
