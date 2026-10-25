# Первая установка: Ubuntu / ХорёкCloud

Выполняет владелец сервера; Codex и GitHub не получают SSH. Нужны Ubuntu 22.04/24.04, 2 vCPU, 4 GB RAM, Docker Engine с Compose plugin, Python 3, curl и Cosign 3.1.4. Установите Docker из официального apt-репозитория Docker, Cosign из официального релиза Sigstore с проверкой контрольной суммы/подписи. Скрипт намеренно не выполняет curl|sh и не устанавливает непроверенные бинарники.

Скопируйте проверенный checkout проекта на сервер. Из корня:

```bash
sudo bash deploy/install.sh moii-dev/premium-bot production
sudoedit /opt/premium/production/app.env
# BOT_TOKEN=<основной токен>; другие параметры из .env.example
sudo docker login ghcr.io
```

Для приватного GHCR используйте отдельный read:packages credential только на VPS; вводите пароль интерактивно. Root Docker credentials дают доступ к registry, храните /root/.docker с правами 700. Проверьте `sudo docker manifest inspect ghcr.io/moii-dev/premium-bot:sha-<commit>` и `sudo cosign version`.

Если переносите существующего бота: остановите старый процесс, создайте проверенную SQLite Backup API копию, перенесите ВСЮ data (включая скрытые файлы, media, очередь и models) в /opt/premium/production/data. Сохраняется путь внутри контейнера /app/data. Не запускайте старую и новую инсталляцию одновременно. Назначьте перенесённым данным UID/GID 10001 вручную после проверки пути; installer существующих владельцев не меняет.

Installer идемпотентен: сохраняет app.env, data и backups; обновляет только проверенные deploy-скрипты/Compose/units. Таймер без approved.json ничего не устанавливает. Далее выполните DEPLOYMENT.md.

Staging устанавливается отдельно: `sudo bash deploy/install.sh moii-dev/premium-bot staging`, отдельный BOT_TOKEN в /opt/premium/staging/app.env. Не держите два ресурсоёмких окружения постоянно на 4 GB: после проверки остановите staging и его timer. Development использует обычный docker-compose.yml и отдельный .env/data volume.

## Команды подготовки чистого VPS (выполняет владелец)

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl python3
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' "$(dpkg --print-architecture)" "$VERSION_CODENAME" | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
# Для x86_64; для ARM выберите arm64 и соответствующий checksum.
mkdir -p /tmp/premium-cosign-install
cd /tmp/premium-cosign-install
curl -fLO https://github.com/sigstore/cosign/releases/download/v3.1.4/cosign-linux-amd64
curl -fLO https://github.com/sigstore/cosign/releases/download/v3.1.4/cosign_checksums.txt
grep ' cosign-linux-amd64$' cosign_checksums.txt | sha256sum --check --strict
sudo install -o root -g root -m 755 cosign-linux-amd64 /usr/local/bin/cosign
cosign version
# Вернитесь в проверенный checkout проекта перед запуском deploy/install.sh.
```

Checksum загружается через TLS из того же официального релиза; для более строгой bootstrap-проверки проверьте подпись релиза по инструкции Sigstore. Сам updater затем требует keyless подпись каждого образа.
