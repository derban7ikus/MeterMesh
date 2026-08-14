# syntax=docker/dockerfile:1.7

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    METERMESH_SIDECAR_PORT=2222 \
    METERMESH_SIDECAR_WORK_DIR=/tmp/metermesh

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client openssh-server rsync \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /run/sshd /run/metermesh /etc/metermesh \
             /var/lib/metermesh/ssh /tmp/metermesh \
 && chmod 0755 /run/sshd /run/metermesh /etc/metermesh \
 && chmod 0700 /var/lib/metermesh/ssh /tmp/metermesh

WORKDIR /app

# The sidecar has no API or frontend. These are the exporter dependencies only;
# state_5.sqlite and provider files are supplied as read-only runtime mounts.
COPY unibase.py codex_usage.py opencode_usage.py remote_replica.py ./
COPY docker/sidecar/command.py /usr/local/bin/metermesh-sidecar-command
COPY docker/sidecar/entrypoint.sh /usr/local/bin/metermesh-sidecar-entrypoint
COPY docker/sidecar/sshd_config /etc/ssh/sshd_config.metermesh

RUN chmod 0755 /usr/local/bin/metermesh-sidecar-command \
               /usr/local/bin/metermesh-sidecar-entrypoint \
 && chmod 0600 /etc/ssh/sshd_config.metermesh

EXPOSE 2222

ENTRYPOINT ["/usr/local/bin/metermesh-sidecar-entrypoint"]
