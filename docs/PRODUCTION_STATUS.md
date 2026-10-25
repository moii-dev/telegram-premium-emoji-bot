# Production: первый запуск 25 октября 2026

## Активная версия

CreatePremiumEmojiBot работает на предоставленном владельцем Ubuntu 22.04 amd64 VPS (2 vCPU, 4 GB RAM). Владелец отдельно подтвердил точный digest перед запуском.

- Commit приложения: c87430c89d7900ccd2b4c65a32627a0520cd7614.
- Образ: ghcr.io/moii-dev/premium-bot@sha256:29687538edc971d0ee949d4b01cd6be33d754a44708dce06f64fd9ae18381e16.
- Успешный GitHub CI/publish: https://github.com/moii-dev/premium-bot/actions/runs/40223031111 .
- Контейнер: premium-production-bot-1, healthy, restart count 0 при финальной проверке.
- USER 10001:10001, read-only rootfs, cap_drop ALL, no-new-privileges, CPU/RAM/PID limits; входящие порты не опубликованы.
- Текущий runtime расходовал около 172 MiB RAM в покое.

Docker, Compose и Cosign 3.1.4 установлены на сервере. Образ независимо проверен Cosign на VPS: issuer GitHub OIDC, identity workflow pipeline.yml@refs/heads/main. GHCR credential имеет только read:packages и хранится в root-only Docker configuration, отдельно от BOT_TOKEN. Токен Telegram сохранён прежним.

## Данные и резервные копии

Корень: /opt/premium/production. Секреты: app.env, root:root 600. Пользовательские файлы и SQLite: data/, UID/GID 10001, private directory. В контейнере путь остаётся /app/data.

Согласованный snapshot после штатного завершения старого бота: 47 файлов, 179278386 bytes. SQLite Backup API, integrity_check и foreign_key_check выполнены. При импорте проверены SHA256 архива и каждого исходного файла.

После запуска на VPS подтверждено не только количество строк, но и полное совпадение всех исходных значений в таблицах:

| Таблица | Сохранено строк |
|---|---:|
| users | 5 |
| emojis | 41 |
| packs | 11 |
| processing_tasks | 20 |
| emoji_media | 20 |
| emoji_source_media | 4 |

Все прежние Telegram file_id сохранены. 46 исходных файлов media/models (кроме изменяемой SQLite) совпали по SHA256. База прошла integrity/foreign key checks после запуска, heartbeat обновляется.

Сохранённые копии:

- Локально в проекте: .tools/vps-migration/20261025T190109Z/ (не в Git).
- На VPS: /opt/premium/production/backups/20261025T190109Z/ — полный исходный архив, API backup SQLite, manifest и отдельная SQLite/WAL view.
- На VPS: /opt/premium/production/backups/20261025T190654547048Z/ — дополнительный backup updater перед первым production-стартом, result.json со статусом installed.

Автоматическое удаление этих копий не включалось. Старые пользовательские файлы, локальный том и история Git не удалялись.

## Локальный старый экземпляр

premiumbot-bot-1 штатно остановлен (exit 0), restart policy переключена на no. Том premiumbot_bot-data сохранён. Не запускайте его с тем же production-токеном параллельно VPS. Для development/staging используйте другой BOT_TOKEN и отдельные данные; прежний локальный .env содержит production credential и не изменялся.

## Updater и расписание

Служба premium-update-production.service, timer premium-update-production.timer. Проверка каждые пять минут: OnCalendar=*-*-* *:0/5:00, RandomizedDelaySec=30, Persistent=true. Календарный интервал исправляет ситуацию Ubuntu 22.04, когда после ручного запуска/GC oneshot OnUnitInactiveSec не имел следующего события.

Автоматический tick реально наблюдался; timer находится в waiting и показывает следующий запуск. Повторная проверка текущего approved digest не пересоздала контейнер и не добавила backup. Flock-проверка службы под удерживаемой блокировкой завершилась безопасно. На диске остаются только два созданных production backup.

Cosign trust cache направлен через TUF_ROOT в /opt/premium/production/cache/tuf, writable внутри systemd sandbox. Это проверено реальным cosign initialize под ProtectHome=read-only/ProtectSystem=strict. Host updater совместим с системным Python 3.10 и отдельно проверяется в CI на 3.10/3.12.

Новый push в main публикует подготовленный образ после всех проверок, но НЕ одобряет его установку. Для следующего обновления владелец должен подтвердить новый конкретный digest и записать approved.json по DEPLOYMENT.md. Текущий approved.json соответствует активному образу.

## Реально проверено на VPS

- Реальная авторизация Telegram getMe, без вывода токена.
- Cosign identity/digest и GHCR pull с read-only credential.
- Offline hardened container smoke: Pillow/OpenCV, GIF/MPEG4/H264/H265 → VP9/WebM, corrupt input rejection, real SQLite/WAL, file preservation.
- Настоящий rembg/ONNX CPU inference u2netp на публичном NASA fixture с memory/CPU limits в отдельном disposable volume.
- Реальный запуск через updater, дополнительный Backup API snapshot, Compose health, свежий heartbeat, zero restart, отсутствие второго работающего локального экземпляра.
- Совпадение всех исходных записей шести пользовательских таблиц и SHA256 сохранённых media/models после старта.
- Действующий systemd calendar timer и idempotent same-version check.
- По сети сервер публикует только SSH; локальный resolver слушает loopback. Новых update/app портов нет.

Автоматический rollback проверен тестами и локальными симуляциями. Ошибку релиза на работающем production намеренно не провоцировали. Отдельный живой staging Telegram bot не запускался: отдельный staging token не предоставлялся. Проверка реального пользовательского диалога — отправить боту тестовое фото/GIF из Telegram.

## Проверка состояния владельцем

На VPS:

```bash
docker ps --filter name=premium-production-bot-1
docker inspect --format '{{.State.Health.Status}} {{.RestartCount}}' premium-production-bot-1
systemctl list-timers premium-update-production.timer --no-pager
systemctl status premium-update-production.service --no-pager
journalctl -u premium-update-production.service -n 30 --no-pager
cat /opt/premium/production/current.json
```

Не выводите app.env или Docker Config.Env в публичные логи. Docker bot logs могут содержать персональные данные; храните их приватно.

## Ограничения внешних сервисов

GitHub Actions разрешены, default GITHUB_TOKEN permissions read-only, publish job получает только нужные packages/id-token permissions. Репозиторий остаётся приватным. API защиты private main вернул 403: требуется GitHub Pro или публичный репозиторий; тариф и видимость не менялись. Серверное одобрение digest и проверка подписи остаются обязательными.

Telegram CI/CD notifications не настроены: отдельный notification bot token/chat не предоставлялись. Основной BOT_TOKEN для этих уведомлений не использовался. Отсутствие уведомлений не влияет на обновления.
