FROM python:3.12-slim
WORKDIR /app
COPY v2/ ./v2/
ENV PYTHONUNBUFFERED=1 ETF_DATA_DIR=/data
RUN mkdir -p /data
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD python3 -c "import urllib.request,json; d=json.load(urllib.request.urlopen('http://127.0.0.1:8765/health',timeout=8)); raise SystemExit(0 if d.get('ok') else 1)"
CMD ["python3", "v2/server.py", "--serve", "--host", "0.0.0.0", "--port", "8765"]
