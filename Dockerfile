FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
# non-free fuer unrar (offizielles RARLAB-Tool, kann Dateien > 4 GB)
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb x11vnc openbox \
        novnc websockify \
        python3 unrar 7zip \
        tini procps ca-certificates \
        fonts-liberation fonts-noto-core fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

# Downloads ohne Nachfrage nach /downloads (Chromium-Enterprise-Policy)
COPY policy.json /etc/chromium/policies/managed/chromium-dl.json
# Startseite, leitet auf den versionierten noVNC-Pfad weiter
COPY novnc-index.html /usr/share/novnc/index.html
COPY start.sh /usr/local/bin/start.sh
COPY link-opener/app.py /opt/link-opener/app.py
COPY extractor/extractor.py /opt/extractor/extractor.py

# Laeuft mit beliebiger UID (z.B. --user 99:100 unter Unraid)
RUN chmod 755 /usr/local/bin/start.sh \
    && mkdir -p /data /downloads /tmp/.X11-unix \
    && chmod 1777 /tmp/.X11-unix \
    && chmod 777 /data /downloads \
    && v="$(dpkg-query -W -f='${Version}' novnc | tr -c 'A-Za-z0-9.\n' '-')" \
    && ln -s . "/usr/share/novnc/novnc-$v" \
    && sed -i "s/@VERSION@/$v/" /usr/share/novnc/index.html \
    && chmod 644 /usr/share/novnc/index.html

ENV HOME=/data \
    DISPLAY=:1 \
    SCREEN=1920x1080 \
    VNC_PASSWORD= \
    UMASK=000 \
    NOVNC_PORT=6081 \
    PORT=8099 \
    PASSWORD= \
    EXTRACT_ENABLED=true \
    EXTRACT_DELETE=false \
    EXTRACT_INTERVAL=15

VOLUME ["/data", "/downloads"]
EXPOSE 6081 8099

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/start.sh"]
