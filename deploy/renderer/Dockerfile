# Operator must provide an approved official Python 3.13 Debian image by digest.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp LANG=C.UTF-8
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-impress fontconfig && rm -rf /var/lib/apt/lists/*
COPY deploy/renderer/requirements.lock /app/renderer-requirements.lock
RUN python -m pip install --no-cache-dir -r /app/renderer-requirements.lock
COPY core /app/core
COPY agents /app/agents
COPY branding /app/branding
COPY web/static/brand /app/web/static/brand
COPY deploy/renderer/entrypoint.py /app/renderer_entrypoint.py
USER 65532:65532
ENTRYPOINT ["python","/app/renderer_entrypoint.py"]
