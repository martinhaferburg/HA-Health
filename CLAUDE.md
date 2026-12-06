# HA Health – Projektwissen für Claude Code

Persönlicher Gesundheitsassistent von Martin (Wolfsburg, schreibt Deutsch, will kurze Antworten, Tokens knapp).
Home-Assistant-Add-on (Slug `local_ha_health`): FastAPI + Jinja2 + SQLite, Claude-API-Auswertung, per Tailscale
unter https://ha-health.hound-degree.ts.net erreichbar (Heimnetz: Port 8098, intern 8000), Login per PIN-Cookie.
Zugehörige iOS-App (Expo/EAS): Repo `martinhaferburg/ha-health-ios`.

## Layout
- `ha_health/config.yaml` – Add-on-Version (`version:` bei jeder Änderung erhöhen!), `map: addons:rw`
- `ha_health/app/` – main.py (Routen, Hintergrund-Threads), api.py (iOS-API /api/v1), db.py (Schema),
  ha.py (HA-Anbindung), dash.py (Dashboard-Kacheln), ai.py (Claude), checks.py (Gesundheits-Checks),
  aerzte.py, importers.py, labs.py, paperless.py, updater.py, templates/, static/
- `ha_health/app/seed_private.py` – NUR lokal im Add-on, gitignored (Arztdaten). Nie committen. `CONZEPT.md` ebenso.

## Update-Weg
Push auf `main` → Add-on holt sich per updater.py (alle 6 h, Button „Jetzt prüfen“ in den Einstellungen)
die neue Version in /addons/ha_health → HA erkennt sie (ha_manage_app: check_updates, dann update).
Nach Versionssprung Protokoll prüfen („Application startup complete“).

## Datenmodell / Konzepte
- Tabelle `vitals` (type, label, value, unit, start_utc, end_utc, source), UNIQUE über alle Felder. Typen `HKQuantityTypeIdentifier…`
  (eigene: HAScale… = Waage, HAToothbrushing = Zähneputzen in min, HAToothbrushBattery). Dashboard-Kacheln: dash.py METRICS.
- Quellen: iPhone (Apple Health), „Waage (HA)“ (Renpho QN, ha.archive_scale), „Zahnbürste (HA)“ (Oral-B iO, ha.archive_brush),
  „Home Assistant“ (ARCHIVE_SENSORS). Hintergrund: `_brush_loop` alle 15 min.
- Ärzte sind Freitext-Namen (keine FK); aerzte.scan() ordnet per key()/canon() zu.
- Claude-Aufrufe: Modell claude-sonnet-5-5, `thinking` deaktiviert (sonst leere Antworten bei max_tokens).
- iOS-WebView: window.print() und Datei-Downloads funktionieren nicht → Teilen/Kopieren nutzen.
- iOS-API: `/api/v1/config`, `/healthkit/samples`, `/outbox` (Waagenwerte für Apple Health; die App markiert eigene
  Schreibvorgänge mit Metadata `HAHealthOrigin`, Server ignoriert sie beim Rücklesen).

## Home-Assistant-Entitäten (Auszug)
- Waage: `sensor.bad_qn_scale_a4_c1_38_cb_ba_69_martin_s_*` (weight, body_fat_percentage, …)
- Zahnbürste: `sensor.io_series_d269*` (dauer, batterie, putzmodus, druck, sektor)
- Kalender: `calendar.cal_share`

## Roadmap
Themenseiten (Schilddrüse, Harnsäure, Psoriasis, Arthritis), Teilen-Extension→Paperless, Medikamenten-Erinnerungen,
Widget/Siri, Face ID, Doctolib via Kalender/Mail-Regel, Backup-Restore, Zähneputzen → Apple Health (nächstes iOS-Update),
Dashboard-Kacheln für Muskel/Wasser/Knochen/Grundumsatz. EAS-Update der iOS-App ausstehend/zu prüfen.

## Regeln
Keine Zugangsdaten, PIN, Tokens oder Arztdaten ins Repo. Commit-Trailer: Co-Authored-By + Claude-Session.
