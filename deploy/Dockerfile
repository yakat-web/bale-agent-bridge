# Polling receiver (no-host mode) in a container. No inbound ports needed:
# it long-polls Bale outbound. Token via environment, data on a volume.
FROM python:3.12-slim
WORKDIR /app
COPY agent/bale_polling.py agent/bale_polling.py
COPY agent/polling-config.example.json /etc/bale-bridge/polling-config.json
RUN useradd --system --home /var/lib/bale-bridge bale-bridge \
 && mkdir -p /var/lib/bale-bridge && chown bale-bridge /var/lib/bale-bridge
USER bale-bridge
VOLUME ["/var/lib/bale-bridge"]
# Override the config by mounting your own polling-config.json over
# /etc/bale-bridge/polling-config.json (see docker-compose.yml).
ENTRYPOINT ["python3", "agent/bale_polling.py", \
  "--config", "/etc/bale-bridge/polling-config.json", \
  "--data-dir", "/var/lib/bale-bridge"]
