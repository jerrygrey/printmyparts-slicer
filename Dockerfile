FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SLICER_TMP_DIR=/work

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        "prusa-slicer=2.9.2+dfsg-1" \
    && test "$(dpkg-query --show --showformat='${Version}' prusa-slicer)" = "2.9.2+dfsg-1" \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --requirement requirements.txt

RUN groupadd --gid 10001 slicer \
    && useradd --uid 10001 --gid slicer --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin slicer \
    && mkdir -p /work \
    && chown 10001:10001 /work

COPY app.py .
COPY config/ /app/config/
COPY tests/fixtures/cube.stl /tmp/prusaslicer-smoke-cube.stl

RUN mkdir -p /tmp/prusaslicer-smoke/home/.config /tmp/prusaslicer-smoke/home/.cache /tmp/prusaslicer-smoke/tmp /tmp/prusaslicer-smoke/config/vendor \
    && cp /app/config/PrusaSlicer.ini /tmp/prusaslicer-smoke/config/ \
    && cp /usr/share/PrusaSlicer/profiles/PrusaResearch.ini /tmp/prusaslicer-smoke/config/vendor/ \
    && cp /usr/share/PrusaSlicer/profiles/PrusaResearch.idx /tmp/prusaslicer-smoke/config/vendor/ \
    && HOME=/tmp/prusaslicer-smoke/home TMPDIR=/tmp/prusaslicer-smoke/tmp \
       prusa-slicer \
         --datadir /tmp/prusaslicer-smoke/config \
         --printer-profile "Original Prusa MK4 0.4 nozzle" \
         --print-profile "0.15mm SPEED @MK4 0.4" \
         --material-profile "Prusament PLA @PG" \
         --threads 1 \
         --save /tmp/prusaslicer-smoke/used-config.ini \
         --export-gcode \
         --output /tmp/prusaslicer-smoke/cube.gcode \
         /tmp/prusaslicer-smoke-cube.stl \
    && test -s /tmp/prusaslicer-smoke/cube.gcode \
    && { grep -E '^(print_settings_id|printer_settings_id|filament_settings_id) =' /tmp/prusaslicer-smoke/used-config.ini || true; } \
    && grep -Fq 'print_settings_id = 0.15mm SPEED @MK4 0.4' /tmp/prusaslicer-smoke/used-config.ini \
    && grep -Fq 'printer_settings_id = Original Prusa MK4 0.4 nozzle' /tmp/prusaslicer-smoke/used-config.ini \
    && grep -Fq 'filament_settings_id = "Prusament PLA @PG"' /tmp/prusaslicer-smoke/used-config.ini \
    && rm -rf /tmp/prusaslicer-smoke /tmp/prusaslicer-smoke-cube.stl

USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).read()"

CMD ["python", "-m", "app"]
