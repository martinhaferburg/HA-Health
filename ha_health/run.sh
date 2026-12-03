#!/bin/sh
# Start-Skript der HA-App „HA Health“
set -e
OPT=/data/options.json
opt() { jq -r --arg k "$1" '.[$k] // empty' "$OPT"; }

export APP_PIN="$(opt pin)"
export ANTHROPIC_API_KEY="$(opt anthropic_api_key)"
export ANTHROPIC_MODEL="$(opt anthropic_model)"
export HA_CALENDAR="$(opt kalender)"
export HA_SENSORS="$(opt sensoren)"
# Home-Assistant-API über den Supervisor – kein eigenes Token nötig
export HA_URL="http://supervisor/core"
export HA_TOKEN="${SUPERVISOR_TOKEN}"
TS_AUTHKEY="$(opt tailscale_authkey)"
TS_NAME="$(opt tailscale_name)"; TS_NAME="${TS_NAME:-ha-health}"

mkdir -p /data/tailscale
if [ -n "$TS_AUTHKEY" ] || [ -f /data/tailscale/tailscaled.state ]; then
  echo "[HA Health] starte Tailscale als '$TS_NAME' …"
  tailscaled --tun=userspace-networking --statedir=/data/tailscale --socket=/tmp/tailscaled.sock >/data/tailscale/tailscaled.log 2>&1 &
  for i in $(seq 1 30); do [ -S /tmp/tailscaled.sock ] && break; sleep 1; done
  if tailscale --socket=/tmp/tailscaled.sock up ${TS_AUTHKEY:+--authkey="$TS_AUTHKEY"} --hostname="$TS_NAME" --accept-dns=false --timeout=60s; then
    tailscale --socket=/tmp/tailscaled.sock serve --bg --https=443 http://127.0.0.1:8000 >/dev/null 2>&1 || \
      tailscale --socket=/tmp/tailscaled.sock serve --bg 8000 >/dev/null 2>&1 || echo "[HA Health] WARNUNG: tailscale serve fehlgeschlagen (HTTPS-Zertifikate im Tailnet aktiviert?)"
    URL=$(tailscale --socket=/tmp/tailscaled.sock status --json | jq -r '.Self.DNSName' | sed 's/\.$//')
    echo "[HA Health] ======================================================"
    echo "[HA Health]  erreichbar unter: https://$URL"
    echo "[HA Health] ======================================================"
  else
    echo "[HA Health] FEHLER: Tailscale-Anmeldung fehlgeschlagen – Auth-Key prüfen. Log: /data/tailscale/tailscaled.log"
    tail -n 20 /data/tailscale/tailscaled.log || true
  fi
else
  echo "[HA Health] Kein Tailscale-Auth-Key eingetragen – nur im Heimnetz erreichbar (Port 8098)."
fi

[ -z "$APP_PIN" ] && echo "[HA Health] WARNUNG: PIN ist leer – Anmeldung nicht möglich."
[ -z "$ANTHROPIC_API_KEY" ] && echo "[HA Health] Hinweis: kein Claude-API-Schlüssel – KI-Funktionen sind aus."
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*"
