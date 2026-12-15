FROM python:3.11.11-slim
WORKDIR /app
COPY handl_backend/ ./handl_backend/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENV PYTHONUNBUFFERED=1
# HSEC-09: non-root runtime. Data lives under the app user's home so a named
# volume can be mounted at /home/handl/.handl. The entrypoint chowns the mount
# (root-owned on attach) then drops to uid 1000 — the process stays non-root.
ENV HANDL_DATA_DIR=/home/handl/.handl
RUN useradd --create-home --uid 1000 handl \
    && mkdir -p /home/handl/.handl \
    && chown -R handl:handl /home/handl/.handl /app
USER root
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status==200 else 1)"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python3", "-u", "handl_backend/server.py"]
