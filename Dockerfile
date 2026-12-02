FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOST=0.0.0.0 \
    PORT=4322

# Xvfb + xauth give Chromium a display; fonts matter because a fontless
# container renders blank pages and produces a "successful" empty PDF.
RUN apt-get update && apt-get install -y --no-install-recommends \
      xvfb xauth tini ca-certificates fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv/scribd

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium

COPY . .

RUN useradd -m -u 10001 scribd \
 && mkdir -p /srv/scribd/downloads /srv/scribd/scribd_pages \
 && chown -R scribd:scribd /srv/scribd /ms-playwright

USER scribd
VOLUME ["/srv/scribd/downloads"]
EXPOSE 4322

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["xvfb-run", "-a", "-s", "-screen 0 1366x768x24", "python", "api_server.py"]
