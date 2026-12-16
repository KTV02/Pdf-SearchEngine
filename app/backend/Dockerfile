FROM docker.io/library/python:3.12.15-alpine3.24@sha256:b658b05ce9c4eb97ec6fc19424818a1f31993659c2b505a532f470e83807815d
LABEL org.opencontainers.image.source="https://github.com/KTV02/Pdf-SearchEngine"

# Install system dependencies
RUN apk add --no-cache poppler-utils tesseract-ocr tesseract-ocr-data-deu tesseract-ocr-data-eng tesseract-ocr-data-osd ghostscript qpdf glib libsm libxext libxrender curl iproute2 fontconfig font-dejavu libstdc++ libgcc

# Set work directory
WORKDIR /app

# Install Python dependencies
RUN python -m pip install --no-cache-dir pip==26.2.1 setuptools==79.0.1 wheel==0.46.3
COPY requirements.security.lock ./
RUN python -m pip install --no-cache-dir --no-build-isolation --only-binary=lxml,pikepdf,pillow,psutil,pycryptodome,MarkupSafe,charset-normalizer -r requirements.security.lock

# Create folders
RUN mkdir -p ocr/converted/uploads index_folder tmp

COPY app.py ai_api.py ai_common.py ai_providers.py ai_pull.py ai_runtime.py ai_worker.py ai_sessions.py browser_security.py convert_folder.py indexing.py job_coordinator.py remote_worker.py remote_workers.py request_identity.py search_query.py task_queue.py ./

# Image tag, set by the pipeline. The admin panel shows it, so that a remote index
# worker can run the same image. Last, so it does not invalidate cached layers.
ARG PDFSEARCH_VERSION=""
ENV PDFSEARCH_VERSION=${PDFSEARCH_VERSION}

# Expose Flask port
ENV PDFSEARCH_BIND_ADDRESS=0.0.0.0
EXPOSE 5050

# Run the app
CMD ["python", "app.py"]
