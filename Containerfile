# syntax=docker/dockerfile:1

# ==============================================================================
# Stage 1: base — bare-minimum OL9 FIPS + Python 3.14 + uv + lmer venv
# ==============================================================================
FROM oraclelinux:9-slim-fips AS base

LABEL org.opencontainers.image.title="lmer"
LABEL org.opencontainers.image.description="LLM Environment Runtime — FIPS-compliant modular container"

# FIPS mode is already enabled in the 9-slim-fips base image.
# Python 3.14 satisfies pyproject.toml requires-python >= 3.12 while staying compact.
# libatomic is included (~30 KB) because the runtime `node` addon needs libatomic.so.1.
RUN microdnf -y install --setopt=install_weak_deps=0 --nodocs \
        python3.14 \
        git \
        curl \
        jq \
        which \
        openssl \
        libatomic \
        sudo \
        shadow-utils && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum && \
    alternatives --install /usr/bin/python3 python3 /usr/bin/python3.14 1 && \
    alternatives --set python3 /usr/bin/python3.14

ENV CONTAINER_HOST=unix:///run/podman/podman.sock

# === ROOT: user creation + directory setup ===

ARG BUILD_UID
ARG BUILD_GID

# Create non-root user for development
# Only for development - NOPASSWD allows testing without password prompts
RUN if [ -n "$BUILD_UID" ] && [ -n "$BUILD_GID" ]; then \
        groupadd -g "$BUILD_GID" developer && \
        useradd -m -s /bin/bash -u "$BUILD_UID" -g "$BUILD_GID" developer; \
    else \
        useradd -m -s /bin/bash developer; \
    fi && \
    echo "developer ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# Set up Python environment with FIPS-compliant settings
ENV PYTHONHASHSEED=0
ENV OPENSSL_CONF=/etc/pki/tls/openssl.cnf
ENV OPENSSL_FIPS=1

# Pre-create harness config dirs (developer-owned so single-file bind mounts
# do not leave root-owned parent directories) and the runtime addon mount root.
RUN mkdir -p /home/developer/.claude && \
    mkdir -p /home/developer/.codex && \
    mkdir -p /home/developer/.pi/agent && \
    mkdir -p /home/developer/.gemini/antigravity-cli && \
    mkdir -p /home/developer/.gemini/config && \
    mkdir -p /home/developer/.config/gcloud && \
    mkdir -p /home/developer/.local/bin && \
    chown -R developer:developer /home/developer

RUN mkdir -p /opt/tools/bin /opt/addons && \
    chown -R developer:developer /opt/tools /opt/addons

RUN mkdir -p /Agents/global /workspace /work /napkin /taskdef && \
    echo "CONTAINER_ENV=true" > /etc/container-environment && \
    echo "CONTAINER_TYPE=lmer" >> /etc/container-environment && \
    echo "RESOURCE_LIMITS=cpu:1,memory:2G,procs:512" >> /etc/container-environment && \
    chown -R developer:developer /Agents && \
    chown developer:developer /workspace /work /napkin /taskdef

# Codex lifecycle hooks installed by lmer are system-managed; installed while root.
RUN install -d -m 0755 /etc/codex
COPY --chown=root:root agent-files/codex/requirements.toml /etc/codex/requirements.toml

# === DEVELOPER: uv + python deps ===

USER developer
WORKDIR /Agents/global

# Install uv to /opt/tools (persists when home is bind-mounted)
RUN curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/opt/tools/bin sh && \
    sed -i '/\.local\/bin\/env/d' ~/.bashrc && \
    sed -i '/\.local\/bin\/env/d' ~/.bash_profile 2>/dev/null || true

# Copy dependency-defining files first (cached until pyproject.toml/uv.lock/.mise.toml change)
COPY --chown=developer:developer pyproject.toml uv.lock .mise.toml ./

RUN /opt/tools/bin/uv venv --python /usr/bin/python3.14 && \
    source .venv/bin/activate && \
    /opt/tools/bin/uv sync --no-install-project --no-cache && \
    rm -rf /home/developer/.cache/uv

# /Agents/global/.venv/bin precedes /usr/bin so bare `python3` resolves to the venv.
ENV PATH="/opt/tools/bin:/home/developer/.npm-global/bin:/home/developer/.local/bin:/Agents/global/.venv/bin:${PATH}"

# Base MCP config (empty by default; .mcp.local.json merges into it at start)
RUN mkdir -p /home/developer/.claude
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
RUN chmod +x /home/developer/entrypoint.sh /home/developer/container-limits.sh /home/developer/venv-guard.sh /home/developer/claude-runner.sh

# Verify FIPS mode
RUN python3 -c "import ssl; print('FIPS mode:', ssl.FIPS_mode())" || \
    echo "FIPS mode check not available in this Python version"

# === PROJECT SOURCE — LAST (changes frequently) ===

COPY --chown=developer:developer . .

RUN source .venv/bin/activate && \
    /opt/tools/bin/uv sync --no-cache && \
    rm -rf /home/developer/.cache/uv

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

ARG RUNTIME_DEPS="wget vim tmux tree the_silver_searcher procps-ng"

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
