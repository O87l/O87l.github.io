#!/bin/bash
# Deploy the OTA install service + Cloudflare tunnel to the TierHive server.
# Needs ONE successful SSH session. Prints the public tunnel base URL on success.
set -e
KEY=/home/hatch/.ssh/id_ed25519
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o ConnectTimeout=30 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/tmp/gh_known_hosts -p 6826 root@172.99.188.64"
SCP="scp -i $KEY -o IdentitiesOnly=yes -o ConnectTimeout=30 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/tmp/gh_known_hosts -P 6826"

$SCP ~/workspace/abddev-site/server/installsvc.py root@172.99.188.64:/usr/local/bin/installsvc.py
$SSH 'bash -s' <<'REMOTE'
set -e
mkdir -p /var/lib/installsvc
if [ ! -x /usr/local/bin/cloudflared ]; then
  curl -fsSL -o /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x /usr/local/bin/cloudflared
fi
cat > /etc/systemd/system/installsvc.service <<'EOF'
[Unit]
Description=OTA install host
After=network.target
[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/installsvc.py
Restart=always
MemoryMax=160M
[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/cftunnel.service <<'EOF'
[Unit]
Description=Cloudflare quick tunnel for installsvc
After=network.target installsvc.service
[Service]
ExecStart=/usr/local/bin/cloudflared tunnel --url http://127.0.0.1:8080 --no-autoupdate --logfile /var/log/cftunnel.log
Restart=always
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now installsvc.service
systemctl enable --now cftunnel.service
sleep 14
URL=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' /var/log/cftunnel.log | tail -1)
echo "$URL" > /var/lib/installsvc/public-base.txt
echo "TUNNEL_URL=$URL"
curl -s --max-time 5 http://127.0.0.1:8080/health
echo
REMOTE
