# Polling receiver (no-host mode) in a container. No inbound ports needed:
# it long-polls Bale outbound. Token via environment, data on a volume.
# Pinned by digest (verified against Docker Hub registry 2027-01-01);
# bump tag+digest together.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
WORKDIR /app
COPY agent/bale_polling.py agent/bale_polling.py
COPY agent/polling-config.example.json /etc/bale-bridge/polling-config.json
RUN useradd --system --home /var/lib/bale-bridge bale-bridge \
 && mkdir -p /var/lib/bale-bridge && chown bale-bridge /var/lib/bale-bridge
USER bale-bridge
VOLUME ["/var/lib/bale-bridge"]
# Outbound-only poller: healthy = offset/state file refreshed recently
# (the loop rewrites them every cycle, updates or not).
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
  CMD python3 -c "import os,time,sys; p='/var/lib/bale-bridge/offset.json'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<600 else 1)"
# Override the config by mounting your own polling-config.json over
# /etc/bale-bridge/polling-config.json (see docker-compose.yml).
ENTRYPOINT ["python3", "agent/bale_polling.py", \
  "--config", "/etc/bale-bridge/polling-config.json", \
  "--data-dir", "/var/lib/bale-bridge"]
