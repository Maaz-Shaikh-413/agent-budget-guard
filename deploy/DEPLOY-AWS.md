# AWS EC2 hosted deployment runbook

This runbook deploys the hosted-account service on a separate Ubuntu EC2 instance. Do not reuse an instance or database that belongs to another project.

## 1. AWS prerequisites

- Ubuntu 24.04 LTS EC2 instance; start with at least 2 GiB RAM and 20 GiB gp3 storage.
- Elastic IP attached to the instance.
- A DNS A record (for example `app.example.com`) pointing to that Elastic IP.
- Security Group inbound rules: SSH (22) only from your current IP; HTTP (80) and HTTPS (443) from the internet. Do not open port 8000.
- SSH access and a domain you control.

## 2. Install runtime packages

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-v2 nginx certbot python3-certbot-nginx git
sudo systemctl enable --now docker nginx
sudo usermod -aG docker "$USER"
```

Log out and SSH back in so Docker group membership takes effect. Verify with `docker --version` and `docker compose version`.

## 3. Get the project onto the instance

Clone the clean public repository (or securely copy the release archive), then enter its project directory:

```bash
git clone https://github.com/Maaz-Shaikh-413/agent-budget-guard.git
cd agent-budget-guard
```

If deploying from a release ZIP instead, upload and extract it, then `cd` into the directory containing `compose.hosted.yaml`.

## 4. Start hosted mode

```bash
sudo mkdir -p data backups
sudo chown -R 10001:10001 data
sudo docker compose -f compose.hosted.yaml up -d --build
sudo docker compose -f compose.hosted.yaml ps
sudo docker compose -f compose.hosted.yaml logs --tail=100 app
```

The app binds to `127.0.0.1:8000`; keep it private behind Nginx. Do not publish port 8000 in the EC2 Security Group or change the Compose bind to `0.0.0.0` on the host.

## 5. Configure Nginx and HTTPS

Copy `deploy/nginx-agent-budget-guard.conf.example` to `/etc/nginx/sites-available/agent-budget-guard`, replace every `YOUR_DOMAIN` with your real DNS name, and verify the certificate paths after Certbot runs:

```bash
# First create a temporary HTTP-only Nginx configuration.
sudo tee /etc/nginx/sites-available/agent-budget-guard > /dev/null <<'EOF'
server {
    listen 80;
    server_name app.example.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

sudo ln -s /etc/nginx/sites-available/agent-budget-guard /etc/nginx/sites-enabled/agent-budget-guard
sudo nginx -t && sudo systemctl reload nginx

# Obtain the certificate.
sudo certbot --nginx -d app.example.com

Replace `app.example.com` with your domain. Certbot should update the TLS configuration; inspect the resulting Nginx file and confirm it still proxies to `127.0.0.1:8000`, passes the original `Host`, and sets `X-Forwarded-Proto https`.

## 6. Verify the hosted flow

1. Open `https://app.example.com/` and confirm the landing page loads.
2. Create a test account at `/signup`, sign in, and confirm `/dashboard` is private (signed-out access should redirect to login).
3. In the dashboard, set a small monthly token budget and confirm it is saved.
4. Generate a sync token and copy it once; it is shown only at creation.
5. On the computer containing the user's Codex sessions, from the project root install dependencies and run:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export AGENT_BUDGET_GUARD_SYNC_TOKEN='PASTE_TOKEN_HERE'
python -m agent_budget_guard.cli cloud-sync --url https://app.example.com
```

6. Confirm imported usage appears only in the signed-in account. Revoke/replace the sync token if it was exposed.

## 7. Daily database backup

From the project root, test a backup:

```bash
bash deploy/backup-hosted-db.sh
```

Schedule a daily local backup (example at 02:15 UTC):

```bash
(crontab -l 2>/dev/null; echo '15 2 * * * cd /path/to/agent-budget-guard && BACKUP_DIR=/path/to/agent-budget-guard/backups bash deploy/backup-hosted-db.sh >> /var/log/abg-backup.log 2>&1') | crontab -
```

Copy backups off the EC2 instance to a private, access-controlled destination and periodically test a restore. The database contains account emails, password hashes, sessions, and usage metadata. Protect it and its backups accordingly.

## 8. Before inviting real users

- Confirm DNS, TLS renewal, signup/login, logout, account isolation, manual bundle import, and CLI sync on the live domain.
- Confirm port 8000 is not reachable from the public internet.
- Configure off-instance backups and test restore.
- Publish a privacy policy, terms, account deletion/contact process, and support contact.
- Decide whether open signup is appropriate; there is no email verification or password-reset flow in this release.
- Cloud sync is manual when the user runs the CLI. It is not scheduled/background sync and does not enforce a hard runtime spend limit.

Do not describe the service as fully production-ready until the live checks and operational controls above are complete.
