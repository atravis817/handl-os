FROM python:3.11-slim
WORKDIR /app
COPY handl_backend/ ./handl_backend/
EXPOSE 8787
CMD ["python3", "handl_backend/server.py"]
