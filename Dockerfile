FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Decompress source files stored in the GitHub deployment repository.
RUN python -c "import gzip,pathlib; pathlib.Path('app.py').write_bytes(gzip.decompress(pathlib.Path('app.py.gz').read_bytes())); pathlib.Path('index.html').write_bytes(gzip.decompress(pathlib.Path('index.html.gz').read_bytes()))"
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
