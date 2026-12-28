FROM python:3.13-slim-bookworm

ENV DOCKER=1
ENV ENABLE_PREVIEW_UI=true

WORKDIR "/app"

COPY requirements.txt .
RUN pip install -r requirements.txt
RUN playwright install-deps chromium && playwright install chromium

COPY ConfigurationFile.py .
COPY app.py .
COPY docker_entrypoint.py .
COPY BlueSky.py .
COPY backloggd.py .
COPY goodreads.py .
COPY hardcover.py .
COPY letterboxd.py .
COPY serializd.py .
COPY review_formatting.py .
COPY review_card_renderer.py .
COPY templates ./templates
COPY preview_ui.py .
COPY rss_preview.html .
COPY alerts.py .
CMD ["python", "-u", "docker_entrypoint.py"]