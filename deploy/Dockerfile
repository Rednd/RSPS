# Master server image. Build from the repo root:
#   docker build -f deploy/Dockerfile -t rsps-master .
#   docker run -d -p 8780:8780/tcp -p 8781:8781/udp --name rsps-master rsps-master
FROM python:3.12-alpine
WORKDIR /app
COPY rsps.py ./
COPY rsps ./rsps
EXPOSE 8780/tcp 8781/udp
USER nobody
ENTRYPOINT ["python", "-u", "rsps.py", "master"]
