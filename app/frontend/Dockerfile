FROM docker.io/library/nginx@sha256:2d829ce6bc998fecd1cd72204c358c0c0614bab5edd9471dfcf8b92a49f4d323
LABEL org.opencontainers.image.source="https://github.com/KTV02/Pdf-SearchEngine"

COPY admin.js app.js cloud.js config.js email.js index.html search.js styles.css tasks.js upload.js utils.js /usr/share/nginx/html/
COPY inject-ports-and-start.sh /docker-entrypoint.d/inject-ports-and-start.sh

ENTRYPOINT ["/bin/sh", "/docker-entrypoint.d/inject-ports-and-start.sh"]
