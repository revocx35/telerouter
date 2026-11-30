# telerouter-browser: one Chromium (headful under Xvfb) that the owner signs in to Google with, from telerouter's
# web UI (live screen = CDP screenshots + input). telerouter reads Google Classroom through it (classroom.py).
# Exposes 9230/tcp: a WebSocket relay to Chromium's DevTools protocol that needs the bearer token in /data/shared/token
# (made on first start, 0600, uid 1000; telerouter mounts /data/shared read-only). Chromium's own DevTools port stays
# on the container's loopback.
FROM python:3.13-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      chromium xvfb tini ca-certificates \
      fonts-noto-color-emoji fonts-noto-core fonts-dejavu-core fonts-liberation \
      libgl1-mesa-dri libglx-mesa0 libegl-mesa0 \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* \
 && pip install --no-cache-dir websockets==15.0.1 \
 && useradd --uid 1000 --create-home --shell /usr/sbin/nologin browser \
 && mkdir -p /data && chown 1000:1000 /data && chmod 0700 /data

COPY relay.py /usr/local/bin/telerouter-browser
# RestoreOnStartup=1 ("continue where you left off") is what makes Chromium keep session-only cookies across restarts:
# Google sets one when it rotates its sign-in cookies, and without it every restart ended the Google session.
# No password saving or browser sign-in: the owner's password is only typed into Google's page, never stored.
COPY policies.json /etc/chromium/policies/managed/telerouter.json
RUN chmod 0755 /usr/local/bin/telerouter-browser && chmod 0644 /etc/chromium/policies/managed/telerouter.json

ENV HOME=/data/home SCREEN=1280x800 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
VOLUME ["/data"]
EXPOSE 9230/tcp
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9230/healthz', timeout=4)"
STOPSIGNAL SIGTERM
ENTRYPOINT ["tini", "--"]
CMD ["python", "/usr/local/bin/telerouter-browser"]
