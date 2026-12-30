# One user's Seawall: the HTTP service, plus the tools an agent needs to work on code.
# Build from the repository root:  docker build -f deploy/Dockerfile -t seawall:local .

FROM python:3.14-slim-trixie AS build
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore uv==0.13.1
ENV UV_PROJECT_ENVIRONMENT=/opt/seawall UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /build
# The dependencies first: they change less often than the code, so this layer is usually reused.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra server --no-install-project
COPY src ./src
COPY frontend/terminal ./frontend/terminal
RUN uv sync --frozen --no-dev --extra server --no-editable

FROM node:24-trixie-slim AS node

FROM python:3.14-slim-trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates curl git libatomic1 procps ripgrep unzip \
 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && useradd --uid 10001 --create-home --home-dir /home/agent --shell /bin/bash agent \
 && install -d -o agent -g agent -m 700 /home/agent /home/agent/workspace /state
# Seawall has its own environment, away from the Python the agent uses and installs packages into.
# It is not on PATH, and belongs to root: nothing the agent installs can change it.
COPY --from=build /opt/seawall /opt/seawall

# /home/agent holds the user's files and whatever the agent installs, /state holds Seawall's own data.
# Both are volumes; the rest of the file system is read-only at run time.
ENV HOME=/home/agent \
    SEAWALL_CONFIG_DIR=/state/.seawall \
    SEAWALL_DATA_DIR=/state/.seawall/data \
    SEAWALL_LOGS_DIR=/state/.seawall/logs \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    NPM_CONFIG_PREFIX=/home/agent/.npm-global \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NODE_USE_ENV_PROXY=1 \
    PATH=/usr/local/bin:/usr/bin:/bin:/home/agent/.local/bin:/home/agent/.npm-global/bin
USER 10001:10001
WORKDIR /home/agent/workspace
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --start-interval=1s \
    CMD ["curl", "-fsS", "--noproxy", "*", "-o", "/dev/null", "http://127.0.0.1:8765/healthz"]
ENTRYPOINT ["/opt/seawall/bin/seawall", "serve", "--host", "0.0.0.0", "--workspace", "/home/agent/workspace"]
# One task at a time, at most 100 model calls per message, events kept for 30 days. Sessions may run
# without approvals: what holds the agent in is the container, not somebody who reads every command.
CMD ["--allow-full-auto", "--max-concurrent-runs", "1", "--max-loaded-sessions", "4", "--max-turns", "100", "--keep-events-days", "30"]
