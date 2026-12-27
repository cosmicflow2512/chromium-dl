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
import fcntl
import html
import http.client
import json
import os
import socket
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TARGET = os.environ.get("TARGET_CONTAINER", "").strip()
PORT = int(os.environ.get("PORT", "8099"))
PASSWORD = os.environ.get("PASSWORD", "")
SOCK = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
NOVNC_PUBLIC_PORT = os.environ.get("NOVNC_PUBLIC_PORT", "").strip() or (
    "" if TARGET else os.environ.get("NOVNC_PORT", "6081"))

# Dateien des Entpackers (nur im lokalen Modus, gleicher Container)
_HOME = os.environ.get("HOME", "/data")
STATUS_FILE = os.path.join(_HOME, "extractor-status.json")
REQUEST_FILE = os.path.join(_HOME, "extractor-requests.json")
LOCK_FILE = os.path.join(_HOME, "extractor.lock")
SHOW_LOCAL = not TARGET  # Downloads/Entpacker nur im gleichen Container sichtbar
SHOW_EXTRACTOR = SHOW_LOCAL and os.environ.get("EXTRACT_ENABLED", "true").strip().lower() in ("1", "true", "yes", "ja", "on")


DOWNLOAD_DIR = os.environ.get("EXTRACT_DIR", "/downloads")
_dl_lock = threading.Lock()
_downloads = {}   # Pfad der .crdownload -> Messwerte
_finished = []    # kuerzlich beendete Downloads


def _dl_sampler():
    """Misst alle 2 s die laufenden Chromium-Downloads (*.crdownload).

    Chromium laedt oft unter "Unconfirmed 12345.crdownload" und benennt die
    Datei erst am Ende um. Den echten Namen erkennt der Sampler daher erst,
    wenn im selben Ordner eine neue Datei mit passender Groesse auftaucht.
    """
    known = {}  # Ordner -> Dateinamen (ohne .crdownload) beim letzten Durchlauf
    while True:
        now = time.time()
        seen = set()
        current = {}
        for dirpath, dirnames, filenames in os.walk(DOWNLOAD_DIR):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            current[dirpath] = {n for n in filenames if not n.endswith(".crdownload")}
            for n in filenames:
                if not n.endswith(".crdownload"):
                    continue
                path = os.path.join(dirpath, n)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                seen.add(path)
                with _dl_lock:
                    d = _downloads.get(path)
                    if d is None:
                        _downloads[path] = {"start": now, "size": st.st_size, "t": now,
                                            "speed": 0.0, "mtime": st.st_mtime}
                        continue
                    dt = now - d["t"]
                    if dt > 0:
                        inst = max(0.0, (st.st_size - d["size"]) / dt)
                        d["speed"] = inst if d["speed"] == 0 else 0.6 * d["speed"] + 0.4 * inst
                    d.update(size=st.st_size, t=now, mtime=st.st_mtime)
        with _dl_lock:
            for path in [p for p in _downloads if p not in seen]:
                d = _downloads.pop(path)
                dirpath = os.path.dirname(path)
                new = current.get(dirpath, set()) - known.get(dirpath, set())
                final = None
                best = None
                for n in new:  # neue Datei mit mindestens der zuletzt gemessenen Groesse
                    try:
                        size = os.path.getsize(os.path.join(dirpath, n))
                    except OSError:
                        continue
                    if size >= d["size"] and (best is None or size < best):
                        final, best = os.path.join(dirpath, n), size
                if final is None:
                    cand = path[:-len(".crdownload")]
                    if os.path.exists(cand) and not os.path.basename(cand).startswith("Unconfirmed "):
                        final = cand
                done = final is not None
                name = final if done else path[:-len(".crdownload")]
                size = os.path.getsize(final) if done else d["size"]
                _finished.insert(0, {"name": os.path.relpath(name, DOWNLOAD_DIR),
                                     "state": "done" if done else "cancelled", "size": size,
                                     "duration": max(1.0, now - d["start"]), "t": now})
            del _finished[10:]
            _finished[:] = [f for f in _finished if now - f["t"] < 6 * 3600]
        known = current
        time.sleep(2)


def read_downloads():
    now = time.time()
    with _dl_lock:
        running = []
        for path, d in _downloads.items():
            name = os.path.relpath(path, DOWNLOAD_DIR)[:-len(".crdownload")]
            unconfirmed = os.path.basename(name).startswith("Unconfirmed ")
            if now - d["mtime"] > 60:
                state = "confirm" if unconfirmed and d["size"] == 0 else "stalled"
            else:
                state = "running"
            running.append({"name": "Name folgt am Ende des Downloads" if unconfirmed else name,
                            "state": state, "size": d["size"],
                            "speed": d["speed"] if state == "running" else 0,
                            "duration": now - d["start"]})
        return sorted(running, key=lambda x: -x["duration"]) + list(_finished)


def read_status():
    try:
        with open(STATUS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = [dict(v, key=k) for k, v in data.items()]
    return sorted(items, key=lambda v: v.get("t", 0), reverse=True)


def add_request(key, password):
    """Neuen Versuch beim Entpacker beauftragen (nur fuer bekannte Archive)."""
    if key not in {i["key"] for i in read_status()}:
        raise RuntimeError("Unbekanntes Archiv.")
    with open(LOCK_FILE, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(REQUEST_FILE) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data[key] = {"password": password}
        tmp = REQUEST_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, REQUEST_FILE)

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
 h2{font-size:1rem;margin:28px 0 8px;color:#bbb}
 #ex{list-style:none;padding:0;margin:0}
 #ex li{background:#1c1c1c;border:1px solid #333;border-radius:10px;padding:10px 12px;margin-bottom:8px}
 #ex .n{font-weight:600;word-break:break-all}
 #ex .s{color:#aaa;font-size:.9rem;margin-top:2px;word-break:break-word}
 #ex form{display:flex;gap:8px;margin-top:8px}
 #ex form input{padding:10px;font-size:1rem}
 #ex form button{width:auto;margin:0;padding:10px 14px;font-size:1rem;white-space:nowrap}
 #ex .empty,#dl .empty{color:#777;background:none;border:0;padding:0}
 #dl{list-style:none;padding:0;margin:0}
 #dl li{background:#1c1c1c;border:1px solid #333;border-radius:10px;padding:10px 12px;margin-bottom:8px}
 #dl .n{font-weight:600;word-break:break-all}
 #dl .s{color:#aaa;font-size:.9rem;margin-top:2px}
 #dl .bar{height:4px;border-radius:2px;margin-top:8px;background:linear-gradient(90deg,#3b82f6 30%,#1e3a8a 50%,#3b82f6 70%);background-size:200% 100%;animation:mv 1.2s linear infinite}
 @keyframes mv{from{background-position:100% 0}to{background-position:-100% 0}}
</style></head><body>
<h1>Link in Chromium oeffnen</h1>
<form method="post" action="./">
 <input name="url" type="url" inputmode="url" placeholder="https://..." autofocus required autocomplete="off">
 <button type="submit">Oeffnen</button>
</form>
__VNC__
__MSG__
__EXTRACTOR__
<small>Direktaufruf: __BASE__?url=&lt;Link&gt;</small>
</body></html>"""

EXTRACTOR_HTML = r"""<h2>Downloads</h2>
<ul id="dl"><li class="empty">Keine laufenden Downloads.</li></ul>
<div id="exwrap"><h2>Entpacker</h2>
<ul id="ex"><li class="empty">Noch keine Archive.</li></ul></div>
<script>
function fmtB(b){const u=["B","KB","MB","GB","TB"];let i=0;while(b>=1024&&i<u.length-1){b/=1024;i++;}
  return (i?b.toFixed(b<10?2:1):b.toFixed(0)).replace(".",",")+" "+u[i];}
function fmtT(s){s=Math.round(s);if(s<60)return s+" s";if(s<3600)return Math.floor(s/60)+" min "+(s%60)+" s";
  return Math.floor(s/3600)+" h "+Math.floor(s%3600/60)+" min";}
async function loadDl(){
  try{const r=await fetch("./api/downloads",{cache:"no-store"}); if(!r.ok)return;
    const items=await r.json(); const ul=document.getElementById("dl"); ul.textContent="";
    if(!items.length){ul.appendChild(el("li","empty","Keine laufenden Downloads."));return;}
    for(const d of items){const li=el("li"); li.appendChild(el("div","n",d.name)); let s;
      if(d.state==="running")s="⬇️ "+fmtB(d.size)+" · "+fmtB(d.speed)+"/s · seit "+fmtT(d.duration);
      else if(d.state==="stalled")s="⏸️ Steht seit über 1 min · "+fmtB(d.size)+" · seit "+fmtT(d.duration);
      else if(d.state==="confirm")s="⚠️ Startet nicht – evtl. Nachfrage im Browser (noVNC)";
      else if(d.state==="done")s="✅ Fertig · "+fmtB(d.size)+" in "+fmtT(d.duration)+" ("+fmtB(d.size/d.duration)+"/s) · "+ago(d.t);
      else s="❌ Abgebrochen · "+fmtB(d.size)+" · "+ago(d.t);
      li.appendChild(el("div","s",s)); if(d.state==="running")li.appendChild(el("div","bar"));
      ul.appendChild(li);}
  }catch(e){}
}
const LABEL = {ok:"\u2705 Entpackt", password:"\ud83d\udd12 Passwort fehlt oder falsch",
  waiting:"\u23f3 Wartet auf weitere Teile", error:"\u274c Fehler", running:"\u2699\ufe0f Wird entpackt \u2026"};
function ago(t){const s=Math.max(0,Date.now()/1000-t);
  if(s<60)return "gerade eben"; if(s<3600)return "vor "+Math.floor(s/60)+" min";
  if(s<86400)return "vor "+Math.floor(s/3600)+" h"; return "vor "+Math.floor(s/86400)+" Tagen";}
function el(tag,cls,text){const e=document.createElement(tag); if(cls)e.className=cls; if(text!=null)e.textContent=text; return e;}
function form(key,pw){const f=el("form"); f.method="post"; f.action="./extract";
  const k=el("input"); k.type="hidden"; k.name="key"; k.value=key; f.appendChild(k);
  if(pw){const p=el("input"); p.name="password"; p.type="text"; p.placeholder="Passwort";
    p.autocomplete="off"; p.autocapitalize="off"; p.spellcheck=false; p.required=true; f.appendChild(p);}
  f.appendChild(el("button",null,pw?"Entpacken":"Erneut versuchen")); return f;}
let busy=false;
async function load(){
  if(busy||document.activeElement&&document.activeElement.closest("#ex form"))return;
  busy=true;
  try{const r=await fetch("./api/status",{cache:"no-store"}); if(!r.ok)return;
    const items=await r.json(); const ul=document.getElementById("ex"); ul.textContent="";
    if(!items.length){ul.appendChild(el("li","empty","Noch keine Archive.")); return;}
    for(const it of items){const li=el("li");
      li.appendChild(el("div","n",it.name));
      let s=(LABEL[it.status]||it.status)+" \u00b7 "+ago(it.t);
      if(it.status==="ok"&&it.out)s+=" \u2192 "+it.out;
      li.appendChild(el("div","s",s));
      if(it.msg&&it.status!=="ok")li.appendChild(el("div","s",it.msg));
      if(it.status==="password")li.appendChild(form(it.key,true));
      else if(it.status==="error"||it.status==="waiting")li.appendChild(form(it.key,false));
      ul.appendChild(li);}
  }catch(e){}finally{busy=false;}
}
load(); setInterval(load,5000);
loadDl(); setInterval(loadDl,2000);
</script>"""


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
        extra = ""
        if SHOW_LOCAL:
            extra = EXTRACTOR_HTML
            if not SHOW_EXTRACTOR:
                extra = "<style>#exwrap{display:none}</style>" + extra
        page = page.replace("__EXTRACTOR__", extra)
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
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/api/downloads":
            body = json.dumps(read_downloads() if SHOW_LOCAL else [])
            return self._send(200, body, "application/json; charset=utf-8")
        if parts.path == "/api/status":
            body = json.dumps(read_status() if SHOW_EXTRACTOR else [])
            return self._send(200, body, "application/json; charset=utf-8")
        q = urllib.parse.parse_qs(parts.query)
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
        form = urllib.parse.parse_qs(self.rfile.read(n).decode(errors="replace"), keep_blank_values=True)
        if urllib.parse.urlsplit(self.path).path == "/extract":
            if not SHOW_EXTRACTOR:
                return self._page("Entpacker ist nicht aktiv.", ok=False)
            try:
                add_request(form.get("key", [""])[0], form.get("password", [""])[0])
            except Exception as e:
                return self._page(f"Fehler: {e}", ok=False)
            return self._page("Auftrag an den Entpacker uebergeben, er startet beim naechsten Durchlauf.", ok=True)
        self._handle(form.get("url", [""])[0])


if __name__ == "__main__":
    mode = f"Ziel-Container: {TARGET}" if TARGET else "lokal (gleicher Container)"
    print(f"Link-Opener auf Port {PORT}, {mode}", flush=True)
    if SHOW_LOCAL:
        threading.Thread(target=_dl_sampler, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
