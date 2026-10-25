#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
source /etc/os-release
[[ $ID == ubuntu && ( $VERSION_ID == 22.04 || $VERSION_ID == 24.04 ) ]] || exit 1
[[ $(dpkg --print-architecture) == amd64 ]] || { echo 'First release supports amd64 only'; exit 1; }
repo=${1:?Usage: sudo bash deploy/install.sh owner/repository [production|staging]}
environment=${2:-production}
[[ $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || exit 1
[[ $environment == production || $environment == staging ]] || exit 1
for tool in docker python3 cosign curl; do command -v "$tool" >/dev/null; done
docker info >/dev/null
docker compose version
curl --silent --show-error --connect-timeout 15 -o /dev/null https://ghcr.io/v2/
root=/opt/premium/$environment
install -d -m 700 "$root" "$root/backups" "$root/cache" "$root/cache/tuf"
if [[ ! -d $root/data ]]; then install -d -o 10001 -g 10001 -m 700 "$root/data"; fi
[[ $(stat -c %u "$root/data") == 10001 ]] || { echo 'Review data ownership manually'; exit 1; }
install -o root -g root -m 600 deploy/compose.yml "$root/compose.yml"
install -o root -g root -m 700 deploy/updater.py "$root/updater.py"
if [[ ! -f $root/app.env ]]; then install -m 600 /dev/null "$root/app.env"; fi
chmod 600 "$root/app.env"
install -d -m 700 /root/.docker /root/.cache
cat > /etc/systemd/system/premium-update-$environment.service <<EOF
[Unit]
Description=Approved premium bot pull deployment ($environment)
After=docker.service network-online.target
Requires=docker.service
[Service]
Type=oneshot
User=root
UMask=0077
Environment=HOME=/root
EnvironmentFile=-$root/notify.env
ExecStart=/usr/bin/python3 $root/updater.py --root $root --repository $repo
TimeoutStartSec=1800
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=$root /run /root/.docker /root/.cache
ProtectHome=read-only
PrivateTmp=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
EOF
cat > /etc/systemd/system/premium-update-$environment.timer <<EOF
[Unit]
Description=Check local approval every 5 minutes
[Timer]
OnBootSec=2min
OnCalendar=*-*-* *:0/5:00
RandomizedDelaySec=30
Persistent=true
[Install]
WantedBy=timers.target
EOF
systemd-analyze verify /etc/systemd/system/premium-update-$environment.service /etc/systemd/system/premium-update-$environment.timer
systemctl daemon-reload
systemctl enable --now premium-update-$environment.timer
echo "Fill $root/app.env, authenticate GHCR, then create approved.json. No deployment performed."
