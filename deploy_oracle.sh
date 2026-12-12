#!/usr/bin/env bash
# Deploy field_management to an Oracle Cloud Always Free VM (Ubuntu 22.04/24.04).
# Run as root on the VM:  sudo bash deploy_oracle.sh
set -euo pipefail

APP_DIR="/opt/field_management"
REPO_URL="${REPO_URL:-}"   # optional git remote; if empty, expects code already in APP_DIR
DOMAIN="${DOMAIN:-}"        # optional domain for nginx + TLS

echo "==> 1. System packages"
apt-get update
apt-get install -y ca-certificates curl gnupg lsb-release git ufw

echo "==> 2. Docker"
if ! command -v docker >/dev/null 2>&1; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    systemctl enable --now docker
fi

echo "==> 3. Cloudflare Tunnel (optional, for HTTPS without a domain)"
if ! command -v cloudflared >/dev/null 2>&1; then
    ARCH="$(dpkg --print-architecture)"
    case "$ARCH" in
        amd64) CF_DEB="cloudflared-linux-amd64.deb" ;;
        arm64) CF_DEB="cloudflared-linux-arm64.deb" ;;
        *) echo "Unsupported arch $ARCH for cloudflared; skipping."; CF_DEB="" ;;
    esac
    if [ -n "$CF_DEB" ]; then
        curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/$CF_DEB" -o /tmp/cloudflared.deb
        dpkg -i /tmp/cloudflared.deb || apt-get -f install -y
    fi
fi

echo "==> 4. App directory"
mkdir -p "$APP_DIR"
if [ -n "$REPO_URL" ]; then
    if [ -d "$APP_DIR/.git" ]; then
        git -C "$APP_DIR" pull --ff-only
    else
        git clone "$REPO_URL" "$APP_DIR"
    fi
fi
cd "$APP_DIR"

echo "==> 5. Environment"
if [ ! -f .env.docker ]; then
    cat > .env.docker <<'EOF'
DEBUG=False
SECRET_KEY=change-me-to-a-long-random-string
ALLOWED_HOSTS=*
DJANGO_SUPERUSER_EMAIL=admin@example.com
DJANGO_SUPERUSER_PASSWORD=change-me
ESS_EMBED_SCHEDULER=0
EOF
    echo "    Created .env.docker — EDIT IT NOW before continuing."
fi

echo "==> 6. Build & start"
docker compose up -d --build

echo "==> 7. Reverse proxy is handled by the docker-compose 'nginx' service (port 80)."
echo "    No host-level nginx is configured, to avoid binding port 80 twice"
echo "    (the container nginx already owns it). Static files come from the"
echo "    'staticfiles' named volume mounted into that container."

echo "==> 8. Firewall"
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

echo "==> 9. (Optional) Cloudflare Tunnel for HTTPS"
echo "    Run:  cloudflared tunnel --url http://localhost:80"
echo "    Or create a named tunnel: cloudflared tunnel create fieldmgmt && cloudflared tunnel route dns fieldmgmt <your-domain>"

echo "==> DONE. App should be reachable on http://<vm-ip>/ (or tunnel URL)."
echo "    Logs: docker compose -f $APP_DIR/docker-compose.yml logs -f web"