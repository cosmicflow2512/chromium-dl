# chromium-dl

Chromium im Docker-Container mit Bedienung im Browser (noVNC). Gedacht für
Downloads von One-Click-Hostern über einen Unraid-Server. Alles steckt in **einem** Container:

| Dienst | Port | Zweck |
|---|---|---|
| noVNC | 6081 | Chromium im Browser bedienen |
| Link-Opener | 8099 | Link einfügen → öffnet sich als neuer Tab im laufenden Chromium |
| Entpacker | – | entpackt fertige ZIP-/RAR-/7z-Downloads automatisch |

Basis: Debian bookworm-slim mit Chromium, Xvfb, Openbox, x11vnc, noVNC/websockify,
Python 3 (nur Standardbibliothek), unrar (RARLAB, Debian non-free), 7-Zip und tini.

## Installation auf Unraid

Das Image wird per GitHub Actions automatisch gebaut und nach
`ghcr.io/cosmicflow2512/chromium-dl:latest` geschoben: bei jedem Push auf `main` und einmal pro Woche
für Chromium-Updates.

1. Das Paket ist nach dem ersten Build privat. Entweder unter GitHub → Packages →
   Package settings auf **Public** stellen oder auf Unraid mit `docker login ghcr.io`
   (Token mit `read:packages`) anmelden.
2. Template auf Unraid laden, im Unraid-Terminal:
   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-Chromium-DL.xml https://raw.githubusercontent.com/cosmicflow2512/chromium-dl/main/unraid/chromium-dl.xml
   ```
   Danach unter Docker → **Add Container** → Template **Chromium-DL** auswählen,
   die Pfade prüfen und auf **Apply** klicken. Läuft noch ein alter Chromium-Container
   auf denselben Ports, den vorher stoppen.
3. Das Profil unter `/data` bleibt erhalten, wenn derselbe Pfad wie bisher gemappt ist.

## Variablen

| Variable | Standard | Bedeutung |
|---|---|---|
| `VNC_PASSWORD` | leer | Passwort für noVNC (leer = ohne) |
| `PASSWORD` | leer | Passwort für den Link-Opener (HTTP Basic Auth, Benutzername egal) |
| `NOVNC_PUBLIC_PORT` | `6081` | Host-Port von noVNC, für den Link auf der Link-Opener-Seite (Unraid-Template: `6072`) |
| `SCREEN` | `1920x1080` | Auflösung des virtuellen Bildschirms |
| `UMASK` | `000` | umask für neue Dateien |
| `EXTRACT_ENABLED` | `true` | automatisches Entpacken an/aus |
| `EXTRACT_DELETE` | `false` | Archiv(e) nach erfolgreichem Entpacken löschen |
| `EXTRACT_INTERVAL` | `15` | Sekunden zwischen zwei Prüfungen von `/downloads` |
| `CHROMIUM_FLAGS` | leer | zusätzliche Chromium-Startparameter |

Empfohlene Extra Parameters: `--user 99:100 --shm-size=1g --restart=unless-stopped`

## Link-Opener

- `http://<server>:8099/` öffnen, Link einfügen, auf **Öffnen** tippen.
  Am besten als Lesezeichen auf dem Home-Bildschirm.
- Auf Unraid öffnet Rechtsklick → **WebUI** diese Seite. Der Knopf **Chromium anzeigen (noVNC)**
  führt zur Chromium-Oberfläche. Wird der Host-Port von noVNC geändert, auch
  `NOVNC_PUBLIC_PORT` anpassen.
- Direktaufruf: `http://<server>:8099/?url=<Link>`. Steht Text vor dem Link, wird er
  ignoriert, es zählt der erste `http(s)://`-Link.
- **iPhone, Teilen-Menü:** Kurzbefehl mit „URL kodieren“ (Kurzbefehl-Eingabe) und
  „URLs öffnen“ auf `http://<server>:8099/?url=` plus die kodierte URL. Dazu
  „Im Share-Sheet anzeigen“ einschalten.
- **Android:** z. B. mit der App „HTTP Shortcuts“ als Teilen-Ziel.

So funktioniert's: Der Link-Opener sucht den laufenden Chromium-Prozess und startet
Chromium mit denselben Parametern und dem Link noch einmal. Chromium erkennt die laufende
Instanz am gleichen Profil, gibt den Link dorthin weiter und beendet sich sofort.

Optional kann `link-opener/app.py` auch als eigener Container neben einem anderen
Chromium-Container laufen (`TARGET_CONTAINER=<name>`, Docker-Socket gemountet). Dieses
Repo braucht das nicht.

## Download- und Entpacker-Anzeige

Die Link-Opener-Seite zeigt unter dem Eingabefeld zwei Listen. Sie aktualisieren sich
von selbst, solange die Seite offen ist:

- **Downloads:** laufende Downloads mit bisher geladener Größe, Geschwindigkeit und Dauer.
  Fertige und abgebrochene Downloads bleiben einige Stunden stehen.
  Grenzen: Chromium lädt oft unter `Unconfirmed 12345.crdownload` und benennt die Datei
  erst am Ende um. Den Namen gibt es deshalb erst nach dem Download, und weil die
  Gesamtgröße unbekannt ist, gibt es auch keine Prozent- oder Restzeitanzeige.
- **Entpacker:** die letzten Archive mit Status ✅ entpackt, 🔒 Passwort fehlt oder falsch,
  ⏳ wartet auf weitere Teile, ❌ Fehler. Bei 🔒 gibt es ein Feld fürs Passwort, bei ⏳ und ❌
  den Knopf **Erneut versuchen**. Das Passwort landet nur kurz in
  `/data/extractor-requests.json` und wird nach dem Versuch wieder entfernt.

## Entpacker

- Überwacht `/downloads` samt Unterordnern. Laufende Downloads (`*.crdownload`) werden
  ignoriert. Ein Archiv gilt als fertig, wenn sich seine Größe nicht mehr ändert.
- Entpackt nach `/downloads/<Archivname>/`. Vorhandene Dateien werden übersprungen,
  nicht überschrieben.
- Mehrteilige RAR-Archive (`.part1.rar`, `.part01.rar` …) werden über den ersten Teil
  entpackt. Fehlen noch Teile, gibt es einen neuen Versuch, sobald ein Teil dazukommt.
- RAR wird mit `unrar` (RARLAB) entpackt, ZIP und 7z mit 7-Zip. Beide schaffen Dateien über 4 GB.
- Passwortgeschützte Archive werden nicht automatisch erneut versucht. Das Passwort
  lässt sich auf der Link-Opener-Seite eingeben.
- Bei Fehlern werden halb entpackte Reste entfernt. Status und Fehler stehen im Container-Log.
- Alte RAR-Mehrteiler (`.rar` + `.r00`, `.r01` …) sind ungetestet.

## Fehlerbehebung

**`this._sock.sendString is not a function`:** Der Browser mischt gecachte noVNC-Dateien eines
früheren Containers (gleiche IP und gleicher Port) mit den aktuellen. noVNC über
`http://<server>:<port>/` öffnen, nicht direkt über `/vnc.html`. Die Startseite leitet auf einen
Pfad mit noVNC-Version weiter und umgeht so den alten Cache. Alternativ die Websitedaten für
diese Adresse im Browser löschen.

## Sicherheit

- **Nicht ins Internet freigeben.** Für unterwegs ein VPN nutzen (WireGuard, Tailscale).
- Chromium läuft mit `--no-sandbox`, weil die Chromium-Sandbox in normalen Docker-Containern
  ohne zusätzliche Rechte nicht funktioniert. Deshalb gibt es oben im Fenster eine Warnleiste.
- `PASSWORD` und `VNC_PASSWORD` gehen über einfaches HTTP. Im Heimnetz oder per VPN ist das okay.
- Der Link-Opener nimmt nur `http(s)://`-Links an. Es läuft keine Shell, also gibt es auch
  keine Befehlsinjektion über die URL.

## Lokal bauen

```bash
docker build -t chromium-dl .
```

```bash
docker run -d --name Chromium-DL --user 99:100 --shm-size=1g -p 6081:6081 -p 8099:8099 -v ./data:/data -v ./downloads:/downloads chromium-dl
```
