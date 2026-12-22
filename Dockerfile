FROM python:3.12-slim

ARG KUSTOMIZE_VERSION=v5.5.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ripgrep \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Kustomize kurulumu
RUN curl -sSL "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2F${KUSTOMIZE_VERSION}/kustomize_${KUSTOMIZE_VERSION}_linux_amd64.tar.gz" \
    | tar -xz -C /usr/local/bin/ \
    && chmod +x /usr/local/bin/kustomize

# Kurum içi CA sertifikanız varsa yorum satırını açıp sertifikayı proje köküne koyun:
# COPY kurum-ca.crt /usr/local/share/ca-certificates/kurum-ca.crt
# RUN update-ca-certificates

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY repos.yaml git_ops.py server.py ./

RUN mkdir -p /repos && useradd -m -u 1000 mcpuser && chown -R mcpuser:mcpuser /app /repos
USER mcpuser

EXPOSE 8000
CMD ["python", "server.py"]
