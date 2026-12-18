
FROM python:3.12-alpine

WORKDIR /app

COPY app/playlist_sync.py /app/playlist_sync.py

CMD ["python", "-u", "/app/playlist_sync.py"]
