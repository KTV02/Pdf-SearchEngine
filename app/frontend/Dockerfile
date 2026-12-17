FROM docker.io/library/nginx:1.31.7-alpine@sha256:892bb2152464f0c5d8972593a5f5afaf8054552580b699d95f8ff4af08c2d33d
LABEL org.opencontainers.image.source="https://github.com/KTV02/Pdf-SearchEngine"
LABEL org.opencontainers.image.licenses="AGPL-3.0-only"

COPY admin.js app.js cloud.js config.js email.js index.html search.js styles.css tasks.js upload.js utils.js workers.js /usr/share/nginx/html/
COPY inject-ports-and-start.sh /docker-entrypoint.d/inject-ports-and-start.sh

ENTRYPOINT ["/bin/sh", "/docker-entrypoint.d/inject-ports-and-start.sh"]
