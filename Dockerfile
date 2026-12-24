FROM python:3.12-slim-bookworm

# ffmpeg encodes the status video. DejaVu is the font used on posters and cards.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY jellyinlinerequests ./jellyinlinerequests

ENV PYTHONUNBUFFERED=1
EXPOSE 8080
USER 1000:1000
CMD ["python", "-m", "jellyinlinerequests"]
