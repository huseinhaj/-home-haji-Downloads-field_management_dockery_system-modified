# Deploy to Oracle Cloud Always Free

## Prerequisites
- Oracle Cloud account (Always Free tier: 4 OCPUs, 24 GB RAM ARM or 2x AMD VMs).
- Create a VM: Ubuntu 22.04/24.04, open ports 22, 80, 443 in security list.
- SSH into the VM.

## Steps
1. Copy project to VM (or set REPO_URL and run the script):
   ```bash
   scp -r . ubuntu@<vm-ip>:/opt/field_management
   ```
   (Run from the project root on your machine. Or `git clone` on the VM via REPO_URL.)
2. On the VM:
   ```bash
   cd /opt/field_management
   sudo bash deploy_oracle.sh
   ```
3. Edit `/opt/field_management/.env.docker` (SECRET_KEY, superuser, etc.) then re-run:
   ```bash
   sudo docker compose up -d --build
   ```
4. (No domain) Use Cloudflare Tunnel for HTTPS:
   ```bash
   cloudflared tunnel --url http://localhost:80
   ```
   Share the generated trycloudflare.com URL.

## Backups
- Nightly DB dump cron (container name = compose project + service, i.e. `field_management-db-1`):
  ```bash
  0 2 * * * docker exec field_management-db-1 pg_dump -U field_user field_db | gzip > /opt/backups/db_$(date +\%F).sql.gz
  ```
  If your compose project name differs, find it with `docker compose ps`.
- Code backup: `tar czf backup.tar.gz /opt/field_management --exclude=.git --exclude=media --exclude=staticfiles`

## Notes
- Google Forms / other APIs: set keys in .env.docker.
- The embedded schedulers are OFF by default on docker (ESS_EMBED_SCHEDULER=0); celery-beat handles them.
- Railway invoice unpaid: migrate data via `pg_dump`/`pg_restore` from Railway to the Oracle VM.
- Media uploads live inside the `web` container's filesystem (not a volume). Back them up with
  `docker cp field_management-web-1:/app/media /opt/backups/media` before rebuilds, or add a
  `media` volume to docker-compose.yml.
- The Dockerfile now detects GDAL/GEOS libraries for both amd64 and arm64, so either Oracle
  VM shape (AMD or ARM) works. ARM builds take longer (Playwright/Whisper).