#!/usr/bin/env python3
"""Entpackt fertige Downloads automatisch: RAR mit unrar (RARLAB),
ZIP und 7z mit 7-Zip (7zz). Beide koennen Dateien ueber 4 GB.

- Laufende Chromium-Downloads heissen *.crdownload und werden ignoriert.
- Eine Datei gilt als fertig, wenn ihre Groesse ueber zwei Durchlaeufe gleich bleibt.
- Mehrteilige RAR-Archive: nur der erste Teil (.part1.rar / .part01.rar)
  wird entpackt. Fehlt noch ein Teil, wird es spaeter erneut versucht.
- Ziel: Ordner mit dem Namen des Archivs neben dem Archiv.
- Bereits verarbeitete Archive merkt sich das Skript in einer Statusdatei.
- Bei Fehlern werden halb entpackte Reste entfernt. Passwortgeschuetzte
  Archive werden nicht automatisch erneut versucht.
- Status der letzten Archive steht in $HOME/extractor-status.json (fuer die
  Link-Opener-Seite). Ueber $HOME/extractor-requests.json kann die Seite einen
  neuen Versuch anstossen, optional mit Passwort.

Umgebungsvariablen:
  EXTRACT_ENABLED   true/false (Standard true)
  EXTRACT_DIR       zu ueberwachender Ordner (Standard /downloads)
  EXTRACT_DELETE    Archiv(e) nach Erfolg loeschen, true/false (Standard false)
  EXTRACT_INTERVAL  Sekunden zwischen den Durchlaeufen (Standard 15)
  EXTRACT_STATE     Statusdatei (Standard $HOME/extractor-state.json)
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time

def env_bool(name, default):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "ja", "on")

ENABLED = env_bool("EXTRACT_ENABLED", "true")
ROOT = os.environ.get("EXTRACT_DIR", "/downloads")
DELETE = env_bool("EXTRACT_DELETE", "false")
INTERVAL = int(os.environ.get("EXTRACT_INTERVAL", "15"))
STATE = os.environ.get("EXTRACT_STATE", os.path.join(os.environ.get("HOME", "/data"), "extractor-state.json"))
HOME = os.environ.get("HOME", "/data")
STATUS_FILE = os.path.join(HOME, "extractor-status.json")
REQUEST_FILE = os.path.join(HOME, "extractor-requests.json")
LOCK_FILE = os.path.join(HOME, "extractor.lock")
STATUS_KEEP = 30           # so viele Archive in der Statusliste
STATUS_MAX_AGE = 7 * 86400  # Eintraege nach 7 Tagen entfernen
RETRY_AFTER = 300  # fehlgeschlagene Archive fruehestens nach 5 min erneut

PART_RE = re.compile(r"\.part(\d+)\.rar$", re.I)
ARCHIVE_RE = re.compile(r"\.(zip|rar|7z)$", re.I)


def log(msg):
    print(f"[entpacker] {msg}", flush=True)


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE)


def _locked_json(path, update):
    """JSON-Datei unter Dateisperre lesen, mit update(data) aendern, schreiben."""
    with open(LOCK_FILE, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        result = update(data)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
        return result


def set_status(key, status, msg="", out=""):
    def upd(data):
        data[key] = {"name": os.path.relpath(key, ROOT), "status": status,
                     "msg": msg[-400:], "out": os.path.relpath(out, ROOT) if out else "",
                     "t": time.time()}
        now = time.time()
        for k in [k for k, v in data.items() if now - v.get("t", 0) > STATUS_MAX_AGE]:
            data.pop(k)
        for k in sorted(data, key=lambda k: data[k].get("t", 0))[:-STATUS_KEEP]:
            data.pop(k)
    _locked_json(STATUS_FILE, upd)


def drop_status(keys):
    def upd(data):
        for k in keys:
            data.pop(k, None)
    _locked_json(STATUS_FILE, upd)


def take_requests():
    """Offene Auftraege der Weboberflaeche holen und aus der Datei entfernen."""
    def upd(data):
        reqs = dict(data)
        data.clear()
        return reqs
    if not os.path.exists(REQUEST_FILE):
        return {}
    return _locked_json(REQUEST_FILE, upd)


def classify(ok, msg):
    if ok:
        return "ok"
    m = msg.lower()
    if "password" in m:
        return "password"
    if "cannot find volume" in m or "missing volume" in m or "unexpected end of archive" in m:
        return "waiting"
    return "error"


def is_first_volume(name):
    m = PART_RE.search(name)
    return m is None or int(m.group(1)) == 1


def volumes_of(path):
    """Alle Dateien, die zu diesem Archiv gehoeren (fuer Loeschen/Groessencheck)."""
    d, name = os.path.split(path)
    m = PART_RE.search(name)
    if not m:
        return [path]
    stem = name[:m.start()]
    rx = re.compile(re.escape(stem) + r"\.part\d+\.rar$", re.I)
    return sorted(os.path.join(d, n) for n in os.listdir(d) if rx.match(n))


def target_dir(path):
    d, name = os.path.split(path)
    m = PART_RE.search(name)
    base = name[:m.start()] if m else ARCHIVE_RE.sub("", name)
    return os.path.join(d, base)


def extract_cmd(path, out, password=""):
    if path.lower().endswith(".rar"):
        # x: mit Pfaden, -o-: vorhandene Dateien nicht ueberschreiben,
        # -p-: nie nach Passwort fragen, -y: alle Rueckfragen mit Ja,
        # -idcdp: ohne Copyright/"Done"/Prozent, Fehlermeldungen bleiben
        pw = "-p" + password if password else "-p-"
        return ["unrar", "x", "-o-", pw, "-y", "-idcdp", path, out + os.sep]
    # -aos: vorhandene Dateien ueberspringen, -p: leeres Passwort statt Rueckfrage,
    # -bso0/-bsp0: keine normale Ausgabe/Fortschritt (Fehler kommen weiter)
    return ["7zz", "x", "-y", "-aos", "-p" + password, "-bso0", "-bsp0", "-o" + out, path]


def extract(path, password=""):
    out = target_dir(path)
    existed = os.path.exists(out)
    os.makedirs(out, exist_ok=True)
    r = subprocess.run(extract_cmd(path, out, password), stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=6 * 3600)
    ok = r.returncode == 0
    noise = re.compile(r"^(Extracting|Creating|RAR\d* archive|All OK|.*\s+OK$)")
    lines = [l.strip() for l in (r.stdout + r.stderr).splitlines()]
    msg = " | ".join(l for l in lines if l and not noise.match(l))
    if r.returncode == 11 and "password" not in msg.lower():  # unrar: falsches Passwort
        msg = (msg + " | wrong password").strip(" |")
    if not ok and not existed:
        shutil.rmtree(out, ignore_errors=True)  # halb entpackte Reste weg
    return ok, out, msg or f"Exit-Code {r.returncode}"


def scan(state, sizes):
    seen_sizes = {}
    requests = take_requests()
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [x for x in dirnames if not x.startswith(".")]
        names = set(filenames)
        for name in filenames:
            if not ARCHIVE_RE.search(name) or not is_first_volume(name):
                continue
            path = os.path.join(dirpath, name)
            vols = volumes_of(path)
            # laeuft noch ein Download eines Teils in diesem Ordner?
            if any(n.endswith(".crdownload") for n in names):
                stem = target_dir(name)
                if any(n.startswith(stem) and n.endswith(".crdownload") for n in names):
                    continue
            try:
                sig = [(v, os.path.getsize(v), int(os.path.getmtime(v))) for v in vols]
            except OSError:
                continue
            key = path
            seen_sizes[key] = sig
            if sizes.get(key) != sig:
                continue  # Groesse noch nicht stabil
            entry = state.get(key)
            req = requests.pop(key, None)  # Auftrag von der Weboberflaeche
            if req is None and entry and entry.get("sig") == [list(s) for s in sig]:
                if entry.get("ok") or entry.get("final") or time.time() - entry.get("t", 0) < RETRY_AFTER:
                    continue
            password = (req or {}).get("password", "")
            log(f"entpacke {path}" + (" (mit Passwort)" if password else ""))
            set_status(key, "running")
            ok, out, msg = extract(path, password)
            status = classify(ok, msg)
            # Passwort-Archive nicht immer wieder versuchen (erst wenn sich die Datei aendert)
            final = status == "password"
            state[key] = {"ok": ok, "final": final, "sig": [list(s) for s in sig], "t": time.time()}
            set_status(key, status, "" if ok else msg, out if ok else "")
            if ok:
                log(f"fertig -> {out}")
                if DELETE:
                    for v in vols:
                        try:
                            os.remove(v)
                        except OSError as e:
                            log(f"konnte {v} nicht loeschen: {e}")
                    state.pop(key, None)
            else:
                hint = ("passwortgeschuetzt, Passwort auf der Link-Opener-Seite eingeben" if final
                        else f"neuer Versuch in {RETRY_AFTER // 60} min")
                log(f"FEHLER bei {path}: {msg[-500:] or 'unbekannt'} ({hint})")
            save_state(state)
    # Auftraege, die in diesem Durchlauf nicht drankamen (z.B. Groesse noch
    # nicht stabil), fuer den naechsten Durchlauf zurueckstellen
    leftover = {k: v for k, v in requests.items() if os.path.exists(k)}
    if leftover:
        _locked_json(REQUEST_FILE, lambda data: data.update({**leftover, **data}))
    # Eintraege zu nicht mehr vorhandenen Archiven aufraeumen. Erfolgreich
    # entpackte bleiben in der Statusliste stehen, die uebrigen fliegen raus.
    gone = [k for k in state if not os.path.exists(k)]
    drop_status([k for k in gone if not state[k].get("ok")])
    for k in gone:
        state.pop(k)
    return seen_sizes


def main():
    if not ENABLED:
        log("deaktiviert (EXTRACT_ENABLED=false)")
        return
    log(f"ueberwache {ROOT} alle {INTERVAL}s, Archive loeschen: {DELETE}")
    state = load_state()
    sizes = {}
    while True:
        try:
            sizes = scan(state, sizes)
        except Exception as e:  # Watcher soll nie sterben
            log(f"Fehler im Durchlauf: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
