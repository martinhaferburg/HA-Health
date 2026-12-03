"""Selbst-Update: holt den Code aus GitHub nach /addons/ha_health. HA installiert danach das Update."""
import io
import logging
import os
import re
import zipfile

import httpx

log = logging.getLogger("ha_health")
REPO = os.environ.get("HAH_REPO", "martinhaferburg/ha-health")
TARGET = "/addons/ha_health"
URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/main"


def _ver(text):
    m = re.search(r'^version:\s*"?([\d.]+)', text, re.M)
    return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)


def stage():
    """Lädt neuere Version in den App-Ordner. Rückgabe: Statustext."""
    if not os.path.isfile(f"{TARGET}/config.yaml"):
        return "Kein Zugriff auf den App-Ordner."
    r = httpx.get(URL, timeout=60, follow_redirects=True)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    pre = z.namelist()[0].split("/")[0] + "/ha_health/"
    remote = z.read(pre + "config.yaml").decode()
    with open(f"{TARGET}/config.yaml") as f:
        local = f.read()
    rv = ".".join(map(str, _ver(remote)))
    if _ver(remote) <= _ver(local):
        return f"Aktuell (GitHub {rv})."
    root = os.path.realpath(TARGET)
    for n in z.namelist():
        if not n.startswith(pre) or n.endswith("/"):
            continue
        dest = os.path.realpath(os.path.join(TARGET, n[len(pre):]))
        if not dest.startswith(root + os.sep):
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(z.read(n))
    log.warning("GitHub-Update %s bereitgestellt", rv)
    return f"Version {rv} bereitgestellt – HA installiert sie automatisch (oder: App Store → Nach Updates suchen)."
