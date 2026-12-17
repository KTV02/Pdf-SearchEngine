FROM docker.io/library/python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704
LABEL org.opencontainers.image.source="https://github.com/KTV02/Pdf-SearchEngine"
LABEL org.opencontainers.image.licenses="AGPL-3.0-only"

WORKDIR /app

RUN python -m pip install --no-cache-dir pip==26.2.1 setuptools==79.0.1 wheel==0.46.3
COPY requirements.security.lock ./
RUN python -m pip install --no-cache-dir --no-build-isolation -r requirements.security.lock

COPY processor_api.py processor_module.py task_runner.py ./

CMD ["python", "processor_api.py"]
