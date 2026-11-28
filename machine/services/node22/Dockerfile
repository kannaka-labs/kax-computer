# Rootfs image for a KAX service machine that runs a Node 22 application.
# Built into /srv/kax/fc/services/node22.ext4 by scripts/fc_build_service_rootfs.sh,
# which adds /sbin/init, the vsock agent and the static file server.
#
# There is no ENTRYPOINT and no tini: in the microVM, machine/fc_init.py is
# PID 1 and starts the service command itself. It and the agent run on
# python3, which they name as /usr/local/bin/python3; Debian's is linked there.
# The application is not in this image. It is unpacked onto the machine's
# data disk (scripts/service_install.sh), with node_modules built for this
# base: Debian bookworm, glibc, x86_64, Node 22.
FROM node:22-bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && ln -s /usr/bin/python3 /usr/local/bin/python3 \
 && groupadd --gid 10001 kax \
 && useradd --uid 10001 --gid 10001 --home-dir /home/kax --no-create-home --shell /usr/sbin/nologin kax
