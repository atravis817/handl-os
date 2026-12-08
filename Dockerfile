FROM python:3.11-slim
WORKDIR /app
COPY handl_backend/ ./handl_backend/
ENV PYTHONUNBUFFERED=1
EXPOSE 8787
CMD ["python3", "-u", "handl_backend/server.py"]
