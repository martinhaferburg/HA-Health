# HA Health – lokale Home-Assistant-App

Installation wie bei UBBOM Live-Info:

1. Den Ordner `ha_health` per Samba in die Freigabe **addons** kopieren (→ `\\homeassistant\addons\ha_health`).
2. HA → Einstellungen → Apps → App Store → ⋮ oben rechts → **Nach Updates suchen**.
3. Unter **Lokale Apps** erscheint **HA Health** → Installieren (Bauen dauert 2–5 Min.).
4. Reiter **Konfiguration**: Tailscale-Auth-Key und Claude-API-Schlüssel eintragen → Speichern.
5. **Starten**, dann Reiter **Protokoll**: dort steht `erreichbar unter: https://ha-health.hound-degree.ts.net`.
6. Link öffnen (Tailscale auf dem Gerät muss verbunden sein), PIN eingeben.
7. Unter **Import** `health_archive.db` und den Impfpass hochladen.

Im Heimnetz zusätzlich: `http://<HA-IP>:8098`.
Daten liegen im App-Datenordner und sind in HA-Backups enthalten.
Update: Ordner ersetzen, `version` in `config.yaml` erhöhen, im App Store „Nach Updates suchen“ → Aktualisieren.
