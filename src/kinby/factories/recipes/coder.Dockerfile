# The coding clients of the software factory's coder, appended to kinby's base image.
ARG GH_VERSION=2.82.1
ARG CLAUDE_CODE_VERSION=2.1.332
ARG CODEX_VERSION=0.173.0
ARG BUN_VERSION=1.4.2
ARG PNPM_VERSION=10.34.6
# The release directory of the Antigravity CLI: its version, then its build.
ARG AGY_VERSION=1.5.27-6126849739325440
# The hub appends this recipe to the base image of any revision a workbench picks, and one from
# before the base image shipped Node has no npm. It gets the Node it had then.
ARG FALLBACK_NODE_VERSION=22.23.3
RUN apt-get update \
    && apt-get install --no-install-recommends --yes ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/* \
    && arch="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz" \
        | tar -xz -C /usr/local --strip-components=1 "gh_${GH_VERSION}_linux_${arch}/bin/gh" \
    && case "$arch" in \
        amd64) bun_arch=x64 node_arch=x64 agy_platform=linux-x64/cli_linux_x64 ;; \
        arm64) bun_arch=aarch64 node_arch=arm64 agy_platform=linux-arm/cli_linux_arm64 ;; \
        *) exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/bun.zip \
        "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/bun-linux-${bun_arch}.zip" \
    && unzip -j /tmp/bun.zip "bun-linux-${bun_arch}/bun" -d /usr/local/bin \
    && rm /tmp/bun.zip \
    && curl -fsSL \
        "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}/${agy_platform}.tar.gz" \
        | tar -xzO antigravity > /usr/local/bin/agy \
    && chmod 755 /usr/local/bin/agy \
    && if ! command -v npm >/dev/null; then \
        node="node-v${FALLBACK_NODE_VERSION}-linux-${node_arch}" \
        && curl -fsSL "https://nodejs.org/dist/v${FALLBACK_NODE_VERSION}/${node}.tar.gz" \
            | tar -xz -C /usr/local --strip-components=1 "${node}/bin" "${node}/lib"; \
    fi \
    && npm install --global "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
        "@openai/codex@${CODEX_VERSION}" "pnpm@${PNPM_VERSION}" \
    && npm cache clean --force
# Headless Chromium for browser verification against local dev servers in the run worktree.
ARG PLAYWRIGHT_VERSION=1.64.1
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers
RUN pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
# Claude Code and agy must not update themselves inside a pinned image. Bun has no background
# updater; only `bun upgrade` replaces it, and nothing in the factory runs that.
ENV DISABLE_AUTOUPDATER=1 AGY_CLI_DISABLE_AUTO_UPDATE=true
# Each run worktree installs its own .venv and node_modules. The caches they install from live on
# the instance directory's mount, so they survive an update of the image.
ENV UV_CACHE_DIR=/instance/.state/cache/uv BUN_INSTALL_CACHE_DIR=/instance/.state/cache/bun
