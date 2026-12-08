FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir gunicorn==23.0.0
WORKDIR /srv
COPY innovation.py .
RUN useradd --system worker && mkdir /data && chown worker /data
USER worker
CMD ["gunicorn","--bind","0.0.0.0:8000","--workers","2","--timeout","180","innovation:application"]
