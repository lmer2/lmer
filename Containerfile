# syntax=docker/dockerfile:1

# ==============================================================================
# Stage 0: uv-builder — fetch uv once for bind-mounted sync & base-os copy
# ==============================================================================
FROM oraclelinux:9-slim-fips AS uv-builder

RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        curl \
        tar \
        gzip \
        ca-certificates && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum

RUN mkdir -p /opt/tools/bin && \
    curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/opt/tools/bin sh && \
    chmod -R a+rX /opt/tools && \
    /opt/tools/bin/uv --version

# ==============================================================================
# Stage 1a: core-os — minimal OL9 FIPS + Python 3.14 + git + procps-ng + lmer deps
# ==============================================================================
FROM oraclelinux:9-slim-fips AS core-os

LABEL org.opencontainers.image.title="lmer"
LABEL org.opencontainers.image.description="LLM Environment Runtime — FIPS-compliant modular container"

# FIPS mode is already enabled in the 9-slim-fips base image.
# Python 3.14 satisfies pyproject.toml requires-python >= 3.12 while staying compact.
RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        python3.14 \
        git \
        openssl \
        shadow-utils \
        procps-ng && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum && \
    alternatives --install /usr/bin/python3 python3 /usr/bin/python3.14 1 && \
    alternatives --set python3 /usr/bin/python3.14

ENV CONTAINER_HOST=unix:///run/podman/podman.sock

# Default to uid/gid 1000 so state mounts match an ordinary host user; local
# builds override with BUILD_UID/BUILD_GID. No sudoers entry here so `core`
# (which holds a rw Podman socket when running the platform) stays unprivileged.
ARG BUILD_UID=1000
ARG BUILD_GID=1000

RUN if [ -n "$BUILD_UID" ] && [ -n "$BUILD_GID" ]; then \
        groupadd -g "$BUILD_GID" developer && \
        useradd -m -s /bin/bash -u "$BUILD_UID" -g "$BUILD_GID" developer; \
    else \
        useradd -m -s /bin/bash developer; \
    fi

# Set up Python environment with FIPS-compliant settings
ENV PYTHONHASHSEED=0
ENV OPENSSL_CONF=/etc/pki/tls/openssl.cnf
ENV OPENSSL_FIPS=1

# Pre-create the addon mount root and /Agents/global. Do NOT create
# /home/developer/.lmer here: session images (`base` / `dev` / `browser`)
# treat the existence of /home/developer/.lmer as a mounted global install
# and skip /Agents/global in check-environment.py, hooks, and taskdef lookup.
RUN mkdir -p /opt/addons /Agents/global && \
    chown -R developer:developer /opt/addons /Agents /home/developer

USER developer
WORKDIR /Agents/global

# Copy dependency-defining files first (cached until pyproject.toml/uv.lock change)
COPY --chown=developer:developer pyproject.toml uv.lock ./

RUN --mount=type=bind,from=uv-builder,source=/opt/tools/bin/uv,target=/tmp/uv \
    /tmp/uv venv --python /usr/bin/python3.14 && \
    source .venv/bin/activate && \
    /tmp/uv sync --no-install-project --no-cache && \
    rm -rf /home/developer/.cache/uv

# /Agents/global/.venv/bin precedes /usr/bin so bare `python3` resolves to the venv.
ENV PATH="/Agents/global/.venv/bin:${PATH}"

# Verify FIPS mode
RUN python3 -c "import ssl; print('FIPS mode:', ssl.FIPS_mode())" || \
    echo "FIPS mode check not available in this Python version"

# ==============================================================================
# Stage 1b: core — minimal Python/git/lmer runtime (used with platform addon)
# ==============================================================================
FROM core-os AS core

# Scaffolding for hosts whose user is /home/developer: the platform launcher
# mounts <host home>/.lmer at the identical path, so pre-create it owned by
# `developer` here (in `core` only — NOT in `core-os`, where session images
# inherit it and treat /home/developer/.lmer as a mounted global install).
RUN mkdir -p /home/developer/.lmer

COPY --chown=developer:developer . .

# Next-release builds report <release>+<short sha> (#758). Empty everywhere
# else, which leaves pyproject.toml and the installed version as they were.
ARG LMER_LOCAL_VERSION=
RUN scripts/stamp-version.sh pyproject.toml "${LMER_LOCAL_VERSION}"

RUN --mount=type=bind,from=uv-builder,source=/opt/tools/bin/uv,target=/tmp/uv \
    source .venv/bin/activate && \
    /tmp/uv sync --no-cache && \
    rm -rf /home/developer/.cache/uv && \
    python3 -c 'import importlib.metadata as m, sys; v = m.version("lmer"); l = sys.argv[1]; print("lmer", v); sys.exit(0 if not l or v.endswith("+" + l) else "installed version " + v + " lacks +" + l)' "${LMER_LOCAL_VERSION}"

# Verify core venv python3 + PyYAML
RUN [ "$(command -v python3)" = "/Agents/global/.venv/bin/python3" ] && \
    python3 -c "import sys, yaml; print('PyYAML', yaml.__version__, 'via', sys.executable)"

ARG LMER_BUILD_COMMIT=unknown
ENV LMER_BUILD_COMMIT=${LMER_BUILD_COMMIT}
RUN printf '%s\n' "${LMER_BUILD_COMMIT}" > /Agents/global/BUILD_INFO

# The stamp, readable without running the image: `lmer platform --container
# --release-channel next-release` pins the platform addon and the sessions to
# this commit (#780). Same argument the version check above verified.
LABEL io.lmer.local-version="${LMER_LOCAL_VERSION}"

WORKDIR /home/developer
CMD ["/bin/bash"]

# ==============================================================================
# Stage 1c: base-os — adds curl, jq, gh, glab, uv, sudo, harness dirs & scripts
# ==============================================================================
FROM core-os AS base-os

USER root

# libatomic is included (~30 KB) because the runtime `node` addon needs libatomic.so.1.
RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        curl \
        tar \
        gzip \
        jq \
        which \
        libatomic \
        sudo && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum

# Install GitHub (gh) and GitLab (glab) CLIs directly from release tarballs,
# verified against SHA-256 values pinned here per architecture. The hashes are
# embedded rather than read from the release's own checksum file, so a
# re-uploaded release asset fails the build instead of being accepted. Bump
# the version and both hashes together; because this file is a dev-image build
# input, the image tag changes exactly when the expected bytes change.
ARG GH_VERSION=2.105.0
ARG GH_SHA256_AMD64=79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f
ARG GH_SHA256_ARM64=b1278c75107423d818f1937fd92cafc9e5e9b606631568f68d7fb816f5885a02
ARG GLAB_VERSION=1.131.0
ARG GLAB_SHA256_AMD64=580dbca43835b47267e512476a442f6b2e8785a82b26ccacee22bd7010662b2d
ARG GLAB_SHA256_ARM64=7c4befd271203745b674caae2a69590ea5f9c6e5dee78bd3b40ba0e2a7c74749

RUN set -eu; \
    arch="$(uname -m)"; \
    case "$arch" in \
        x86_64) dl_arch=amd64; gh_sha="${GH_SHA256_AMD64}"; glab_sha="${GLAB_SHA256_AMD64}" ;; \
        aarch64) dl_arch=arm64; gh_sha="${GH_SHA256_ARM64}"; glab_sha="${GLAB_SHA256_ARM64}" ;; \
        *) echo "Unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    fetch_verified() { curl -fsSL "$1" -o "$2"; echo "$3  $2" | sha256sum -c -; }; \
    mkdir -p /tmp/forge-dl/glab-extract; \
    cd /tmp/forge-dl; \
    gh_tar="gh_${GH_VERSION}_linux_${dl_arch}.tar.gz"; \
    fetch_verified "https://github.com/cli/cli/releases/download/v${GH_VERSION}/${gh_tar}" "${gh_tar}" "${gh_sha}"; \
    tar -xzf "${gh_tar}"; \
    install -m 0755 "gh_${GH_VERSION}_linux_${dl_arch}/bin/gh" /usr/local/bin/gh; \
    glab_tar="glab_${GLAB_VERSION}_linux_${dl_arch}.tar.gz"; \
    fetch_verified "https://gitlab.com/gitlab-org/cli/-/releases/v${GLAB_VERSION}/downloads/${glab_tar}" "${glab_tar}" "${glab_sha}"; \
    tar -xzf "${glab_tar}" -C glab-extract; \
    install -m 0755 glab-extract/bin/glab /usr/local/bin/glab; \
    /usr/local/bin/gh --version; \
    /usr/local/bin/glab --version; \
    rm -rf /tmp/forge-dl

# Only for development - NOPASSWD allows testing without password prompts (kept out of core).
RUN echo "developer ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# Pre-create harness config dirs (developer-owned so single-file bind mounts
# do not leave root-owned parent directories).
RUN mkdir -p /home/developer/.claude && \
    mkdir -p /home/developer/.codex && \
    mkdir -p /home/developer/.pi/agent && \
    mkdir -p /home/developer/.gemini/antigravity-cli && \
    mkdir -p /home/developer/.gemini/config && \
    mkdir -p /home/developer/.config/gcloud && \
    mkdir -p /home/developer/.local/bin && \
    chown -R developer:developer /home/developer

RUN mkdir -p /opt/tools/bin && \
    chown -R developer:developer /opt/tools

RUN mkdir -p /workspace /work /napkin /taskdef && \
    echo "CONTAINER_ENV=true" > /etc/container-environment && \
    echo "CONTAINER_TYPE=lmer" >> /etc/container-environment && \
    echo "RESOURCE_LIMITS=cpu:1,memory:2G,procs:512" >> /etc/container-environment && \
    chown developer:developer /workspace /work /napkin /taskdef

# Codex lifecycle hooks installed by lmer are system-managed; installed while root.
RUN install -d -m 0755 /etc/codex
COPY --chown=root:root agent-files/codex/requirements.toml /etc/codex/requirements.toml

# Install uv to /opt/tools (persists when home is bind-mounted)
COPY --from=uv-builder --chown=developer:developer /opt/tools/bin/ /opt/tools/bin/

USER developer
WORKDIR /Agents/global

# /Agents/global/.venv/bin precedes /usr/bin so bare `python3` resolves to the venv.
ENV PATH="/opt/tools/bin:/home/developer/.npm-global/bin:/home/developer/.local/bin:/Agents/global/.venv/bin:${PATH}"

# Base MCP config (empty by default; .mcp.local.json merges into it at start)
COPY --chown=developer:developer .mcp.json /home/developer/.mcp.json

# Shell + git config
RUN echo 'export CLAUDE_CONTAINER=true' >> ~/.bashrc && \
    echo '[ -f /home/developer/container-limits.sh ] && . /home/developer/container-limits.sh /sys/fs/cgroup' >> ~/.bashrc && \
    echo '[ -d /Agents/global ] && export GLOBAL_RULES_MOUNTED=true || echo "⚠️ WARNING: /Agents/global not mounted - running without safety rules!"' >> ~/.bashrc && \
    echo '# Runtime addon overlays mounted read-only under /opt/addons/<name>' >> ~/.bashrc && \
    echo 'for _addon_dir in /opt/addons/*; do' >> ~/.bashrc && \
    echo '    [ -d "$_addon_dir/bin" ] && case ":$PATH:" in *":$_addon_dir/bin:"*) ;; *) PATH="$_addon_dir/bin:$PATH" ;; esac' >> ~/.bashrc && \
    echo '    [ -f "$_addon_dir/env.sh" ] && . "$_addon_dir/env.sh"' >> ~/.bashrc && \
    echo 'done' >> ~/.bashrc && \
    echo 'unset _addon_dir' >> ~/.bashrc && \
    echo '# Auto-activate the workspace venv, probed the same way as the entrypoint (#655)' >> ~/.bashrc && \
    echo '[ -f /home/developer/venv-guard.sh ] && . /home/developer/venv-guard.sh && { lmer_activate_workspace_venv --quiet || true; }' >> ~/.bashrc

ENV CLAUDE_CONTAINER=true

RUN git config --global user.name "Developer" && \
    git config --global user.email "developer@example.com" && \
    git config --global init.defaultBranch main

# === DEVELOPER: entrypoint scripts ===

COPY --chown=developer:developer Ctl/container/entrypoint.sh /home/developer/entrypoint.sh
COPY --chown=developer:developer Ctl/container/container-limits.sh /home/developer/container-limits.sh
COPY --chown=developer:developer Ctl/container/venv-guard.sh /home/developer/venv-guard.sh
COPY --chown=developer:developer libexec/claude-runner.sh /home/developer/claude-runner.sh
# The runner sources these from its own directory.
COPY --chown=developer:developer libexec/claude-trust.sh /home/developer/claude-trust.sh
COPY --chown=developer:developer libexec/claude-agent-files.sh /home/developer/claude-agent-files.sh
RUN chmod +x /home/developer/entrypoint.sh /home/developer/container-limits.sh /home/developer/venv-guard.sh /home/developer/claude-runner.sh

# ==============================================================================
# Stage 1: base — agent session base (core-os + gh + glab + uv + sudo + scripts)
# ==============================================================================
FROM base-os AS base

WORKDIR /Agents/global

# === PROJECT SOURCE — LAST (changes frequently) ===

COPY --chown=developer:developer . .

# Next-release builds report <release>+<short sha> (#758). Empty everywhere
# else, which leaves pyproject.toml and the installed version as they were.
# `uv sync` below re-locks only the root package's version in the image's copy
# of uv.lock; the build then checks the installed version carries the label.
ARG LMER_LOCAL_VERSION=
RUN scripts/stamp-version.sh pyproject.toml "${LMER_LOCAL_VERSION}"

RUN source .venv/bin/activate && \
    /opt/tools/bin/uv sync --no-cache && \
    rm -rf /home/developer/.cache/uv && \
    python3 -c 'import importlib.metadata as m, sys; v = m.version("lmer"); l = sys.argv[1]; print("lmer", v); sys.exit(0 if not l or v.endswith("+" + l) else "installed version " + v + " lacks +" + l)' "${LMER_LOCAL_VERSION}"

# PyYAML guarantee for the container entrypoint interpreter.
RUN [ "$(command -v python3)" = "/Agents/global/.venv/bin/python3" ] && \
    python3 -c "import sys, yaml; print('PyYAML', yaml.__version__, 'via', sys.executable)"

RUN cp -r agent-files/claude/. .claude/

# Note: pre-commit hooks will be installed when running in an actual git repository

ARG LMER_BUILD_COMMIT=unknown
ENV LMER_BUILD_COMMIT=${LMER_BUILD_COMMIT}
RUN printf '%s\n' "${LMER_BUILD_COMMIT}" > /Agents/global/BUILD_INFO

WORKDIR /workspace

ENTRYPOINT ["/home/developer/entrypoint.sh"]
CMD ["/bin/bash"]

# ==============================================================================
# Stage 2: dev — adds compilers and interactive CLI development utilities
# ==============================================================================
FROM base AS dev

USER root

RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        gcc \
        gcc-c++ \
        make \
        python3.14-devel \
        openssl-devel && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum

ARG RUNTIME_DEPS="wget vim tmux tree the_silver_searcher"

RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs epel-release && \
    microdnf -y install --setopt=install_weak_deps=0 --nodocs $RUNTIME_DEPS && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum

USER developer
WORKDIR /workspace

# ==============================================================================
# Stage 3: browser — adds X11/Xvfb/GTK/Chromium shared libs + chrome-agent
# ==============================================================================
FROM dev AS browser

USER root

# System dependencies for headed/headless Chromium (the Chromium binary itself
# is supplied at runtime via `--addon chromium` mounted at /opt/addons/chromium).
RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        alsa-lib \
        at-spi2-atk \
        at-spi2-core \
        cups-libs \
        gtk3 \
        libXcomposite \
        libXdamage \
        libXext \
        libXfixes \
        libXrandr \
        libdrm \
        libxkbcommon \
        libxshmfence \
        mesa-libgbm \
        nss \
        pango \
        xdg-utils \
        libXdmcp \
        libXfont2 \
        xdotool \
        xorg-x11-server-Xvfb \
        xorg-x11-server-common \
        xorg-x11-xauth && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum

# captivus chrome-agent probes /usr/bin/chromium; symlink it to the chromium addon mount.
RUN ln -sfn /opt/addons/chromium/bin/chromium /usr/bin/chromium

USER developer

# captivus chrome-agent (PyPI `chrome-agent`) — pinned 0.x substrate for chrome-agent skill.
RUN /opt/tools/bin/uv tool install --no-cache --python /usr/bin/python3.14 chrome-agent==0.5.8 && \
    chrome-agent --version && \
    rm -rf /home/developer/.cache/uv

WORKDIR /workspace

# Default build target when invoked without --target: keep the minimal base image
# rather than silently building the heavier browser stage.
FROM base AS default
