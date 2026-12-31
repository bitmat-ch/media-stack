FROM python:3.13.18-slim-trixie
RUN pip install --no-cache-dir "httpx==0.28.1" "psycopg[binary]==3.2.10" "tzdata==2025.2" "yt-dlp==2026.8.19" "anthropic==1.10.0" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin wunsch \
 && mkdir /data && chown wunsch /data
COPY server.py wochenmix.py inbox.py entdecken.py filmwunsch.py buchwunsch.py buchkategorien.py lesen.py sofort.py mediathek.py buchmediathek.py buchupload.py /app/
COPY bilder /app/bilder
COPY web /app/web
USER wunsch
EXPOSE 8000
CMD ["python", "/app/server.py"]
