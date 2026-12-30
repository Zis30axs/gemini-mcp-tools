#!/bin/bash
# Idempotent bootstrap: pull code from GitHub, run MCP container, point nginx at it.
set -u
REPO_RAW="https://raw.githubusercontent.com/Zis30axs/gemini-mcp-tools/main"
DIR=/root/mcp
mkdir -p "$DIR" /root/workspace
cd "$DIR" || exit 1

for f in server.py Dockerfile docker-compose.yml; do
  curl -fsSL "$REPO_RAW/$f" -o "$f.tmp" && mv "$f.tmp" "$f"
done

# Password: from cron env, else keep existing .env
if [ -n "${MCP_PASSWORD:-}" ]; then
  printf 'MCP_PASSWORD=%s\n' "$MCP_PASSWORD" > .env
  chmod 600 .env
fi

# Start / update container
if docker compose version >/dev/null 2>&1; then
  docker compose up -d --build
elif command -v docker-compose >/dev/null 2>&1; then
  docker-compose up -d --build
else
  docker build -t gemini-mcp . && \
  (docker rm -f gemini-mcp >/dev/null 2>&1; \
   docker run -d --name gemini-mcp --restart unless-stopped \
     -p 127.0.0.1:8000:8000 --memory=512m \
     --env-file .env -e BASE_URL=https://su30mk2.anthr0p1c.xyz \
     -v /root/workspace:/workspace gemini-mcp)
fi

# Point nginx (port 80, behind NameOcean LB) at the container
echo "nginx diag: conf dir:"; ls -la /root/conf 2>&1 | head -20
echo "nginx diag: master conf:"; nginx -T 2>&1 | head -60
CONF=/root/conf/nginx.conf
if [ -d /root/conf ] && ! grep -q "gemini-mcp-proxy" "$CONF" 2>/dev/null; then
  echo "writing nginx proxy conf to $CONF"
  [ -f "$CONF" ] && cp "$CONF" "$CONF.pre-mcp.bak"
  cat > "$CONF" <<'NGINX'
# gemini-mcp-proxy
server {
    listen 80 default_server;
    server_name _;
    client_max_body_size 32m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 360s;
    }
}
NGINX
  nginx -t && nginx -s reload && echo "nginx reloaded"
else
  echo "nginx conf already ours or /root/conf missing"
fi
curl -s -o /dev/null -w "local container check: %{http_code}\n" --max-time 10 http://127.0.0.1:8000/.well-known/oauth-authorization-server || true
curl -s -o /dev/null -w "local nginx check: %{http_code}\n" --max-time 10 -H "Host: su30mk2.anthr0p1c.xyz" http://127.0.0.1/.well-known/oauth-authorization-server || true
# Self-update: install a crontab entry that re-runs this script every 5 minutes
CRON_LINE="*/5 * * * * MCP_PASSWORD=$(grep -o 'MCP_PASSWORD=.*' .env 2>/dev/null | cut -d= -f2-) bash -c \"curl -fsSL $REPO_RAW/deploy.sh | bash\" >> /root/mcp-deploy.log 2>&1"
( crontab -l 2>/dev/null | grep -v "gemini-mcp-tools/main/deploy.sh"; echo "$CRON_LINE" ) | crontab - 2>/dev/null || true

echo "deploy ok $(date -Is)"
