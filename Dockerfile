# Use Alpine base image which has BusyBox tar 1.37.0, not vulnerable to CVE-2025-45582
# (CVE-2025-45582 only affects GNU tar <= 1.35)
# CVE-2025-60876 fix: Install GNU wget to replace vulnerable BusyBox wget (1.37.0-r30)
# Pinned by digest so a Docker Hub tag compromise can't silently change the
# base image; Dependabot keeps the digest current alongside the tag.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

# CVE-2026-22184 fix: Explicitly upgrade zlib to >= 1.3.1.3 to fix critical buffer overflow
# This critical vulnerability (CVSS 9.3) affects zlib <= 1.3.1.2 in the untgz utility
# Install GNU wget to mitigate CVE-2025-60876 (BusyBox wget vulnerability)
# Upgrade libuuid to >= 2.42.3-r1 for util-linux CVE-2026-53612/53613/53614,
# CVE-2026-76642 and CVE-2026-78408/78409/78410
# Upgrade busybox to >= 1.37.0-r32 for CVE-2026-140044 and musl to >= 1.2.6-r3
# for CVE-2026-107891
# Upgrade sqlite-libs to >= 3.54.1-r1 for CVE-2026-119586
RUN apk add --no-cache --upgrade zlib wget libuuid \
    busybox busybox-binsh ssl_client musl musl-utils sqlite-libs

# Install build dependencies for Python packages with C extensions
RUN apk add --no-cache gcc musl-dev libffi-dev

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POETRY_VERSION=2.4.1 \
    POETRY_HOME="/opt/poetry" \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=false \
    POETRY_VIRTUALENVS_CREATE=true \
    POETRY_CACHE_DIR=/root/.cache/pypoetry

# Add Poetry to PATH
ENV PATH="$POETRY_HOME/bin:$PATH"

# Install system dependencies (if any)
# No system dependencies required for this application

# Install Poetry
RUN pip install "poetry==$POETRY_VERSION"

# Set working directory
WORKDIR /app

# Copy dependency files
COPY pyproject.toml poetry.lock* ./

# Production images exclude dev dependencies (pytest etc.); the compose test
# service overrides this with "--with dev".
ARG POETRY_INSTALL_ARGS="--only main"

# Install dependencies
RUN poetry install --no-root $POETRY_INSTALL_ARGS

# Copy application code
COPY . .

# Install the project
RUN poetry install $POETRY_INSTALL_ARGS

# Drop pip from the final image. Trivy flags the msgpack and setuptools copies
# vendored inside pip (GHSA-6v7p-g79w-8964, CVE-2025-47273); the newest pip
# still vendors the affected versions, so no upgrade clears them. pip is only
# needed to build the image — Poetry installs with its own installer and can
# still create virtualenvs — so removing it fixes the finding for real rather
# than suppressing it, and shrinks the runtime attack surface.
RUN poetry run pip uninstall -y pip setuptools wheel 2>/dev/null || true; \
    pip uninstall -y pip 2>/dev/null || true; \
    rm -rf /root/.cache/virtualenv

# Expose port
EXPOSE 5000

# Default command - use posse entry point (which runs Gunicorn internally)
CMD ["poetry", "run", "posse"]
