FROM python:3.11-slim

# Install SSH client for SSH tunneling support
RUN apt-get update && \
    apt-get install -y --no-install-recommends openssh-client && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd --create-home --shell /bin/bash mcp

WORKDIR /app

# Copy and install. README.md and LICENSE are required at build time, not just
# cosmetic: pyproject declares `readme` and `license-files`, and hatchling fails
# metadata generation if either is missing from the build context.
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN pip install --no-cache-dir .


# Switch to non-root user
USER mcp

# Default config location
ENV K8S_DR_CLUSTER_CONFIG=/config/cluster.yaml
# Safe by default: diagnostics only. Override with -e K8S_DR_MODE=readwrite to
# enable destructive recovery operations (they still require confirm=True).
ENV K8S_DR_MODE=readonly

ENTRYPOINT ["k8s-dr-mcp"]
