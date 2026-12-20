# The toolchain image for the build runner: what a builder customer's Rust,
# C, Python, quantum and KHDL project needs to build and run. It becomes the
# shared, read-only root disk of every runner microVM (build_rootfs.sh).
#
# Nothing here is secret and nothing here is trusted by the host: the guest
# runs a stranger's code.
FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git make gcc g++ libc6-dev pkg-config \
      rustc cargo python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Python with the quantum toolkits the builder's starters use, in one place
# on the read-only disk. Nothing can be installed at run time.
RUN python3 -m venv /opt/py && /opt/py/bin/pip install --no-cache-dir --no-compile \
      numpy pytest qiskit cirq-core pennylane stim amazon-braket-sdk qbraid pyqasm \
    && find /opt/py -name "__pycache__" -prune -exec rm -rf {} + \
    && /opt/py/bin/python -c "import qiskit, cirq, pennylane, stim, braket.circuits, qbraid, pyqasm; print('toolkits ok')"

# KHDL, checked against the published sum.
ARG KHDL_VERSION=v0.11.0
RUN cd /tmp \
    && curl -fsSLO "https://github.com/kannaka-labs/kannaka-hdl/releases/download/${KHDL_VERSION}/kannaka-hdl-linux-x86_64" \
    && curl -fsSLO "https://github.com/kannaka-labs/kannaka-hdl/releases/download/${KHDL_VERSION}/kannaka-hdl-linux-x86_64.sha256" \
    && echo "$(cut -c1-64 kannaka-hdl-linux-x86_64.sha256)  kannaka-hdl-linux-x86_64" | sha256sum -c - \
    && install -m 755 kannaka-hdl-linux-x86_64 /usr/local/bin/kannaka-hdl && rm -f /tmp/kannaka-hdl*

# Solidity: the compiler, and Foundry for contract tests (forge test runs a
# contract's test functions on its own built-in chain). Both pinned by sum.
ARG SOLC_VERSION=0.8.28
ARG SOLC_BUILD=solc-linux-amd64-v0.8.28+commit.7893614a
ARG SOLC_SHA256=9a0fb7e0db2c0641dbae1c5cc645dc686820c83af516226abb1c0a2f76636f25
ARG FOUNDRY_VERSION=v1.11.0
ARG FOUNDRY_SHA256=efd0d8fedb6d8d07c33a66ce3743fe146b63d5f7f673f3e5b77538a0e9088b99
RUN cd /tmp \
    && curl -fsSL -o solc "https://binaries.soliditylang.org/linux-amd64/${SOLC_BUILD}" \
    && echo "${SOLC_SHA256}  solc" | sha256sum -c - \
    && install -m 755 solc /usr/local/bin/solc && rm -f solc \
    && curl -fsSL -o foundry.tgz "https://github.com/foundry-rs/foundry/releases/download/${FOUNDRY_VERSION}/foundry_${FOUNDRY_VERSION}_linux_amd64.tar.gz" \
    && echo "${FOUNDRY_SHA256}  foundry.tgz" | sha256sum -c - \
    && tar -xzf foundry.tgz forge && install -m 755 forge /usr/local/bin/forge && rm -f foundry.tgz forge \
    && solc --version | tail -1 && forge --version | head -1

# The person whose code runs, and the guest's first program.
RUN useradd -u 1000 -m -d /work/home -s /bin/sh builder \
    && ln -s /opt/py/bin/python /usr/local/bin/python \
    && ln -s /opt/py/bin/pytest /usr/local/bin/pytest \
    && ln -s /opt/py/bin/pip /usr/local/bin/pip \
    && mkdir -p /work /proc /sys /dev /tmp /run /opt/rattle \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true
COPY run_init.py /sbin/init
RUN chmod 755 /sbin/init
