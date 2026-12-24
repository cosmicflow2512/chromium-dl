#!/usr/bin/env python3
"""Link-Opener: kleine Weboberflaeche, die einen Link als neuen Tab im
laufenden Chromium oeffnet.

Zwei Betriebsarten:
  * Lokal (TARGET_CONTAINER leer): laeuft im selben Container wie Chromium,
    als derselbe Benutzer. Kein Docker-Socket noetig. Empfohlen.
  * Sidecar (TARGET_CONTAINER gesetzt): eigener Container, greift ueber den
    Docker-Socket per "docker exec" in den Chromium-Container.

Funktionsweise: Ueber den Docker-Socket wird im Ziel-Container per
"docker exec" der laufende Chromium-Hauptprozess gesucht (Benutzer, Programm,
DISPLAY, --user-data-dir). Danach wird Chromium dort ein zweites Mal mit
genau diesen Werten plus der URL gestartet. Chromium erkennt die laufende
Instanz (gleiches Profil) und oeffnet die URL dort als neuen Tab.

Nur Python-Standardbibliothek, keine Abhaengigkeiten.

Umgebungsvariablen:
  TARGET_CONTAINER  nur Sidecar: Name des Chromium-Containers, z.B. Chromium-DL
  PORT              Port der Weboberflaeche (Standard 8099)
  PASSWORD          optional: Passwort (HTTP Basic Auth, Benutzername egal)
  DOCKER_SOCKET     Standard /var/run/docker.sock
  NOVNC_PUBLIC_PORT von aussen erreichbarer noVNC-Port fuer den Link auf der Seite
                    (lokal Standard NOVNC_PORT bzw. 6081, Sidecar: leer = kein Link)
"""
import base64
import html
import http.client
import json
import os
import socket
import subprocess
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TARGET = os.environ.get("TARGET_CONTAINER", "").strip()
PORT = int(os.environ.get("PORT", "8099"))
PASSWORD = os.environ.get("PASSWORD", "")
SOCK = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
NOVNC_PUBLIC_PORT = os.environ.get("NOVNC_PUBLIC_PORT", "").strip() or (
    "" if TARGET else os.environ.get("NOVNC_PORT", "6081"))

# Schritt 1 (als root): Chromium-Hauptprozess ueber die oeffentlich lesbare
# cmdline finden (der ohne --type=, also nicht Renderer/GPU/Zygote) und
# dessen Benutzer ausgeben. exe/environ fremder Prozesse darf root im
# Container ohne CAP_SYS_PTRACE nicht lesen, daher Schritt 2.
FIND_SCRIPT = r"""
for d in /proc/[0-9]*; do
  a0=$(tr '\0' '\n' < "$d/cmdline" 2>/dev/null | head -n1)
  case "$a0" in *crashpad*) continue ;; *chrom*) ;; *) continue ;; esac
  if tr '\0' '\n' < "$d/cmdline" | grep -q -- '^--type='; then continue; fi
  echo "PID=${d#/proc/}"
  awk '/^Uid:/{print "UID="$2} /^Gid:/{print "GID="$2}' "$d/status"
  exit 0
done
echo NOTFOUND
"""

# Schritt 2 (als Benutzer des Prozesses): Programm und alle Startflags
# (u.a. --user-data-dir, --no-sandbox) aus der cmdline, ohne Start-URLs. Chromium sperrt sein eigenes environ, daher DISPLAY & Co. aus einem
# anderen lesbaren Prozess desselben Benutzers holen (z.B. Xvfb/VNC/Wrapper),
# notfalls DISPLAY aus dem X11-Socket ableiten.
DETAIL_SCRIPT = r"""
c=/proc/$1/cmdline
echo "EXE=$(tr '\0' '\n' < "$c" | head -n1)"
tr '\0' '\n' < "$c" | tail -n +2 | grep -E '^--' | sed 's/^/ARG=/'
for d in /proc/[0-9]*; do
  e=$(tr '\0' '\n' < "$d/environ" 2>/dev/null) || continue
  echo "$e" | grep -q '^DISPLAY=' || continue
  echo "$e" | grep -E '^(DISPLAY|HOME|XAUTHORITY|XDG_RUNTIME_DIR|XDG_CONFIG_HOME)=' | sed 's/^/ENV=/'
  exit 0
done
for x in /tmp/.X11-unix/X*; do
  [ -e "$x" ] && echo "ENV=DISPLAY=:${x##*/X}" && exit 0
done
"""


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=30):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def docker(method, path, body=None):
    conn = UnixHTTPConnection(SOCK)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    if resp.status >= 300:
        raise RuntimeError(f"Docker API {resp.status}: {raw.decode(errors='replace').strip()}")
    return raw


def exec_create(cmd, user="0", env=None):
    body = {"AttachStdout": True, "AttachStderr": True, "Tty": True,
            "Cmd": cmd, "User": user}
    if env:
        body["Env"] = env
    path = f"/containers/{urllib.parse.quote(TARGET)}/exec"
    return json.loads(docker("POST", path, body))["Id"]


def run(cmd, user="0"):
    if not TARGET:  # lokal: gleicher Benutzer wie Chromium, user egal
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout
        return out.splitlines()
    eid = exec_create(cmd, user=user)
    out = docker("POST", f"/exec/{eid}/start", {"Detach": False, "Tty": True})
    return out.decode(errors="replace").replace("\r", "").splitlines()


def detect():
    info = {"env": [], "args": []}
    for line in run(["sh", "-c", FIND_SCRIPT]):
        if line == "NOTFOUND":
            raise RuntimeError("Kein laufender Chromium-Prozess im Container gefunden.")
        key, _, val = line.partition("=")
        if key in ("PID", "UID", "GID"):
            info[key.lower()] = val
    if "pid" not in info:
        raise RuntimeError("Chromium-Prozess nicht erkannt.")
    for line in run(["sh", "-c", DETAIL_SCRIPT, "sh", info["pid"]], user=info["uid"]):
        key, _, val = line.partition("=")
        if key == "EXE" and val:
            info["exe"] = val
        elif key == "ENV":
            info["env"].append(val)
        elif key == "ARG":
            info["args"].append(val)
    if "exe" not in info:
        raise RuntimeError("Programmpfad von Chromium nicht lesbar.")
    return info


def open_url_local(info, url):
    env = dict(os.environ)
    env.update(kv.split("=", 1) for kv in info["env"])
    p = subprocess.Popen([info["exe"], *info["args"], url], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        rc = p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return "Gestartet, aber Chromium laeuft noch weiter (evtl. zweite Instanz statt neuer Tab)."
    if rc == 0:
        return "Tab geoeffnet."
    raise RuntimeError(f"Chromium beendet mit Exit-Code {rc}.")


def open_url(url):
    info = detect()
    if not TARGET:
        return open_url_local(info, url)
    user = info["uid"] + (":" + info["gid"] if info.get("gid") else "")
    eid = exec_create([info["exe"], *info["args"], url], user=user, env=info["env"])
    docker("POST", f"/exec/{eid}/start", {"Detach": True, "Tty": True})
    # Bei Erfolg reicht Chromium die URL an die laufende Instanz weiter
    # und beendet sich sofort. Laeuft der Prozess weiter, hat er eine
    # zweite Instanz gestartet (Profil nicht erkannt).
    for _ in range(20):
        time.sleep(0.25)
        st = json.loads(docker("GET", f"/exec/{eid}/json"))
        if not st.get("Running"):
            if st.get("ExitCode") == 0:
                return "Tab geoeffnet."
            raise RuntimeError(f"Chromium beendet mit Exit-Code {st.get('ExitCode')}.")
    return "Gestartet, aber Chromium laeuft noch weiter (evtl. zweite Instanz statt neuer Tab)."


PAGE = """<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Link in Chromium oeffnen</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:640px;margin:0 auto;padding:24px 16px;background:#111;color:#eee}
 h1{font-size:1.2rem;margin:0 0 16px}
 input{width:100%;box-sizing:border-box;font-size:1.05rem;padding:14px;border-radius:10px;border:1px solid #444;background:#1c1c1c;color:#eee}
 button{width:100%;margin-top:12px;font-size:1.1rem;padding:14px;border:0;border-radius:10px;background:#3b82f6;color:#fff}
 a.vnc{display:block;margin-top:12px;font-size:1.1rem;padding:14px;border-radius:10px;border:1px solid #444;color:#eee;text-align:center;text-decoration:none}
 .msg{margin-top:16px;padding:12px;border-radius:10px}
 .ok{background:#14532d}.err{background:#7f1d1d}
 small{color:#888;display:block;margin-top:20px;word-break:break-all}
</style></head><body>
<h1>Link in Chromium oeffnen</h1>
<form method="post" action="./">
 <input name="url" type="url" inputmode="url" placeholder="https://..." autofocus required autocomplete="off">
 <button type="submit">Oeffnen</button>
</form>
__VNC__
__MSG__
<small>Direktaufruf: __BASE__?url=&lt;Link&gt;</small>
</body></html>"""


def clean_url(raw):
    url = (raw or "").strip()
    # Manchmal wird beim Teilen Text vor dem Link mitgeschickt: ersten Link nehmen
    for tok in url.split():
        if tok.startswith(("http://", "https://")):
            return tok
    return None


class Handler(BaseHTTPRequestHandler):
    def _auth_ok(self):
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                return pw == PASSWORD
            except Exception:
                return False
        return False

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _page(self, msg="", ok=True):
        box = f'<div class="msg {"ok" if ok else "err"}">{html.escape(msg)}</div>' if msg else ""
        base = f"http://{html.escape(self.headers.get('Host', ''))}/"
        page = PAGE.replace("__VNC__", self._vnc_link()).replace("__BASE__", base)
        self._send(200, page.replace("__MSG__", box))

    def _vnc_link(self):
        """Link zu noVNC: gleicher Host wie diese Seite, anderer Port."""
        if not NOVNC_PUBLIC_PORT:
            return ""
        try:
            host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname
        except ValueError:
            host = None
        if not host:
            return ""
        if ":" in host:
            host = f"[{host}]"
        url = f"http://{host}:{NOVNC_PUBLIC_PORT}/?autoconnect=1&resize=scale"
        return f'<a class="vnc" href="{html.escape(url)}" target="novnc">Chromium anzeigen (noVNC)</a>'

    def _handle(self, raw_url):
        url = clean_url(raw_url)
        if not url:
            return self._page("Kein gueltiger http(s)-Link.", ok=False)
        try:
            self._page(open_url(url) + " " + url, ok=True)
        except Exception as e:
            self._page(f"Fehler: {e}", ok=False)

    def do_GET(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="link-opener"')
            self.end_headers()
            return
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "url" in q:
            return self._handle(q["url"][0])
        self._page()

    def do_POST(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="link-opener"')
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length", "0"))
        form = urllib.parse.parse_qs(self.rfile.read(n).decode(errors="replace"))
        self._handle(form.get("url", [""])[0])


if __name__ == "__main__":
    mode = f"Ziel-Container: {TARGET}" if TARGET else "lokal (gleicher Container)"
    print(f"Link-Opener auf Port {PORT}, {mode}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
