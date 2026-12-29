# Vyper and Titanoboa in a folder of their own, /opt/vyper, for the build
# machines' shared root disk. Same Debian and Python as runner/Dockerfile.
# add_vyper.sh puts the folder on the disk.
FROM debian:trixie-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends python3 python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock /tmp/requirements.lock
# Compiled here because the disk is read-only: without it every run would
# compile a few thousand modules again.
RUN python3 -m venv /opt/vyper \
    && /opt/vyper/bin/pip install -q --no-cache-dir --no-deps --only-binary :all: --require-hashes -r /tmp/requirements.lock
RUN /opt/vyper/bin/python -m compileall -q --invalidation-mode unchecked-hash /opt/vyper/lib
RUN /opt/vyper/bin/python -c "import boa, vyper; print('vyper', vyper.__version__)"
