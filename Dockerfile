FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY server.py /app/server.py

ENV PORT=8000 \
    WORKSPACE=/workspace \
    BASE_URL=https://www.su30mk2.anthr0p1c.xyz

WORKDIR /workspace
EXPOSE 8000

CMD ["python3", "/app/server.py"]
