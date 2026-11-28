# Rootfs image for a KAX service machine that only serves static files.
# Built into /srv/kax/fc/services/static.ext4 by scripts/fc_build_service_rootfs.sh,
# which adds /sbin/init, the vsock agent and /usr/local/bin/static_server.py.
# Python is all it needs: no Node, no application code in the image.
FROM python:3.12-slim
RUN groupadd --gid 10001 kax \
 && useradd --uid 10001 --gid 10001 --home-dir /home/kax --no-create-home --shell /usr/sbin/nologin kax
