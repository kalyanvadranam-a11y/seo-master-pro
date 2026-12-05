FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Expand the API source archive; frontend is stored as plain UTF-8 index.html.
RUN python -c "import gzip,pathlib; pathlib.Path('app.py').write_bytes(gzip.decompress(pathlib.Path('app.py.gz').read_bytes()))"
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
