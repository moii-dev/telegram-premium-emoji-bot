# Подтверждение и обновление

Одобрение выполняется владельцем сервера, отдельной root-owned записью. Автоматическая публикация в registry сама по себе не разрешает production. Получите digest из успешного publish Summary, проверьте diff, CI, миграции и staging. Подтвердите только обратимо совместимые изменения схемы; schema_policy — явное решение владельца, а не автоматический анализ SQL.

```bash
sudo -i
cd /opt/premium/production
umask 077
cat > approved.tmp <<'EOF'
{"image":"ghcr.io/moii-dev/premium-bot@sha256:ЗАМЕНИТЕ_НА_64_HEX_ИЗ_CI","schema_policy":"backward-compatible"}
EOF
mv approved.tmp approved.json
systemctl start premium-update-production.service
systemctl status premium-update-production.timer
journalctl -u premium-update-production.service -n 50
cat current.json
```

Без ручного запуска таймер применит запись в течение примерно 5 минут. Перед остановкой проверяются repository/digest и Sigstore identity workflow pipeline.yml с main/v-tag. Затем pull по digest, lock, журнал pending, остановка, backup, up --wait, запись current и результата в backups. Повтор установленного digest ничего не делает. Нельзя заменять approved.json в ходе обновления. У updater нет входящих портов и он не исполняет скрипты/Compose из registry.

```bash
sudo -i
cd /opt/premium/production
export DEPLOY_ENV=production APP_ENV=$PWD/app.env DATA_PATH=$PWD/data
export BOT_IMAGE=$(python3 -c 'import json; print(json.load(open("current.json"))["image"])')
docker compose -f compose.yml ps
docker compose -f compose.yml logs --tail 100 bot
```

Логи могут содержать персональные данные: не публикуйте их. Healthcheck проверяет свежесть heartbeat event loop, SELECT SQLite, живую задачу scheduler и Telegram getMe каждые 20 секунд. Начальная готовность требует Telegram; истечение 90 секунд означает unhealthy. Docker restart не перезапускает unhealthy сам по себе: это сигнал оператору, а updater откатывает неготовый старт. Telegram getMe не доказывает доставку пользовательского сообщения: проверьте staging вручную.

Для уведомлений создайте root-only notify.env (600): DEPLOY_NOTIFY_TOKEN и DEPLOY_NOTIFY_CHAT. Используйте отдельного бота. Отказ Telegram не блокирует обновление.
