FROM python:3.11.11-slim
WORKDIR /app
COPY handl_backend/ ./handl_backend/
ENV PYTHONUNBUFFERED=1
ENV HANDL_DATA_DIR=/root/.handl
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status==200 else 1)"
CMD ["python3", "-u", "handl_backend/server.py"]
