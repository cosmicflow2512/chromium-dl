#!/bin/sh
# Startet: Xvfb (virtueller Bildschirm), Openbox (Fenstermanager), x11vnc,
# noVNC (Weboberflaeche), Link-Opener, Entpacker und Chromium (wird neu gestartet,
# falls das Fenster geschlossen wird).
set -u

umask "${UMASK:-000}"
export HOME="${HOME:-/data}"
export DISPLAY="${DISPLAY:-:1}"
mkdir -p "$HOME/profile" "$HOME/.vnc"

# Reste eines frueheren Laufs entfernen (sonst startet Xvfb/Chromium nicht)
n="${DISPLAY#:}"
rm -f "/tmp/.X${n}-lock" "/tmp/.X11-unix/X${n}"
rm -f "$HOME/profile/SingletonLock" "$HOME/profile/SingletonSocket" "$HOME/profile/SingletonCookie"

Xvfb "$DISPLAY" -screen 0 "${SCREEN:-1920x1080}x24" -nolisten tcp &
for i in $(seq 1 50); do [ -e "/tmp/.X11-unix/X${n}" ] && break; sleep 0.1; done

openbox &

if [ -n "${VNC_PASSWORD:-}" ]; then
  x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd" >/dev/null 2>&1
  VNC_AUTH="-rfbauth $HOME/.vnc/passwd"
else
  VNC_AUTH="-nopw"
fi
# shellcheck disable=SC2086
x11vnc -display "$DISPLAY" -forever -shared -localhost -rfbport 5900 $VNC_AUTH -quiet &

websockify --web /usr/share/novnc "${NOVNC_PORT:-6081}" localhost:5900 &

python3 -u /opt/link-opener/app.py &
python3 -u /opt/extractor/extractor.py &

while true; do
  chromium \
    --user-data-dir="$HOME/profile" \
    --no-sandbox \
    --no-first-run \
    --no-default-browser-check \
    --start-maximized \
    ${CHROMIUM_FLAGS:-}
  echo "Chromium beendet, Neustart in 2 s ..."
  sleep 2
done
