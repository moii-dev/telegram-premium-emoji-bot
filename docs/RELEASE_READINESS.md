# Историческая локальная готовность перед первым выпуском

Первый GitHub CI/CD и production deployment уже выполнены. Актуальное состояние: [PRODUCTION_STATUS.md](PRODUCTION_STATUS.md). Ниже сохранён отчёт проверок до внешнего запуска.

# Готовность первого релиза — 25 октября 2026

## Итог

Готово к первому разрешённому запуску CI/CD на GitHub. Исходные блокирующие Docker-уязвимости устранены без исключений: 208 HIGH/CRITICAL записей (42 уникальные CVE) → 0 уязвимостей всех уровней, 0 секретов в финальном образе. 196 записей закрыты обновлением source packages, 12 — исключением неиспользуемых source packages. Размер 480 → 349 MB (-27.33%); OS packages 292 → 91. Анализ: IMAGE_SECURITY.md, каждая исходная запись: IMAGE_VULNERABILITIES.csv.

Production и сквозной GitHub→GHCR→Cosign→VPS путь ещё не проверены настоящим выпуском. Push, публикация, создание GitHub Release и подключение к VPS не выполнялись. Внешние действия требуют подтверждения владельца. Уже работающий Docker-контейнер бота не останавливался и не пересоздавался.

## Финальный runtime

- Wolfi/glibc OCI base pinned sha256:360896efb0753a5701c48f860e17130c205eae5a264797aa3e7ea126ee2923a7.
- Multi-stage: системный pip только в builder, Python wheels установлены в /opt/venv без pip. Runtime без compiler/pip/demo datasets.
- Python 3.12.15-r6, FFmpeg 9.0.2-r6, libxml2 2.15.4-r1; версия фактически загруженной XML-библиотеки проверена.
- Locked Python dependencies не менялись на этом этапе. Pillow 13.0.0 сохраняется.
- /app/data, WAL, media, models, durable queue и entrypoint не изменены. NUMBA_CACHE_DIR направлен в writable /app/data/numba-cache для read-only filesystem.
- Docker image ID финальной локальной сборки: sha256:75f871396a7da1b23bf1fc3aeb895001993721ef39fa2cc7efe954239c89db64. Это идентификатор локального образа из Docker inspect/Trivy, НЕ опубликованная ссылка GHCR image@digest.

## Реально выполненные проверки

| Проверка | Результат |
|---|---|
| Полная финальная Docker-сборка | PASS; reports/cicd/build-release-final.log |
| Trivy 0.76.1 image, ВСЕ severities, vuln+secret, exit-code 1 | PASS: 0 vulnerabilities, 0 secrets; reports/cicd/trivy-release-all.json |
| Python inventory scan | 49 пакетов распознаны, OS inventory — 91 APK |
| pip-audit 2.10.0 locked dependencies | PASS: No known vulnerabilities found |
| Ruff, git diff --check | PASS |
| Trivy source/config | PASS: 90 exported code/config files; misconfig HIGH/CRITICAL, secrets всех уровней; actual .env/data/caches/reports исключены |
| Полный финальный pytest на Wolfi/Python/FFmpeg runtime | 223 passed, 55.21 s; нет skipped |
| actionlint + shellcheck | PASS; actionlint image pinned sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 |
| Workflow/Compose YAML | PASS |
| docker build --check | PASS, no warnings |
| Production Compose config --quiet | PASS, с .env.example, без production token |
| Bash installer syntax | PASS: bash -n на Ubuntu 24.04; сама установка на сервер не выполнялась |
| Container smoke | PASS: UID 10001, read-only rootfs, cap_drop, no-new-privileges, без сети, временный volume |
| Images | PASS: реальные Pillow/OpenCV, все presets с alpha-входом, 100×100 RGBA |
| GIF/video | PASS: реальный GIF, MPEG4/H264/H265 → VP9/WebM, WebM roundtrip, corrupt input rejection |
| ONNX/rembg | PASS: настоящее CPU inference u2netp на публичном NASA astronaut fixture; alpha 0..255, 100×100 |
| SQLite/WAL | PASS: WAL, integrity_check, foreign_key_check, Backup API, история после пересоздания контейнера |
| Media preservation | PASS: тестовый файл сохранён при пересоздании; updater simulations сохраняют файл при rollback |
| Update/rollback | PASS: success, failed health, rollback, failed rollback/manual marker, low disk, incompatible schema, parallel flock, interrupted deployment, rejected signature prevents stop/state changes |

Тестовые инструменты устанавливались только в disposable контейнеры; финальный image ID и отсутствие pip проверялись отдельно. pip-audit в runtime-контейнере использовал --disable-pip --no-deps для полного существующего lockfile (без resolve/ensurepip, которых нет в production); builder pip check подтвердил замкнутость зависимостей. GitHub CI сохраняет обычный pip-audit -r requirements.lock --strict с полным разрешением зависимостей — проверка не ослаблена.

Модель u2netp загружалась с проверяемого rembg release в отдельный тестовый volume. Обычная production модель u2net целиком в этом этапе не загружалась; ONNX CPU ABI и реальное удаление фона проверены с u2netp. Пользовательские модели/файлы не использовались. Удалён только созданный для этого теста volume; production volumes и backups не затронуты.

## GitHub/GHCR/Cosign и updater

Read-only GitHub connector подтвердил moii-dev/premium-bot, private, default branch main, repository not archived. Настройки репозитория не менялись. Workflow проверен actionlint, Actions SHA pins сохранены. GITHUB_TOKEN: contents read по умолчанию; packages write и id-token write только publish. OCI source/revision labels связывают GHCR package с repository/commit.

Публикация допускается после checks, на main/v-tag или ручном запуске main. BuildKit cache, SHA/tag versions, SBOM/provenance сохранены. Перед подписью опубликованный digest повторно сканируется и проходит container smoke именно по этому digest. Cosign keyless использует GitHub OIDC и не требует платных GitHub artifact attestations, в том числе для private repository. Sigstore transparency records раскрывают repository/workflow identity и commit; Telegram token не передаётся.

Updater принимает только ghcr.io/moii-dev/premium-bot@sha256:<64hex>, требует root-owned local approval и backward-compatible schema policy; проверяет certificate issuer и workflow identity main/v-tag, затем pull, flock, backup, graceful stop, health и rollback. Негативный тест доказал: отказ Cosign происходит ДО остановки работающего бота и не изменяет current.json. Положительную криптографическую проверку ИМЕННО нового артефакта можно выполнить только после первого разрешённого выпуска; её здесь не имитировали фиктивной подписью.

## Что изменено этим этапом

- Dockerfile: Debian single-stage → pinned Wolfi multi-stage; обновлённые native пакеты, no runtime pip, version floors, writable numba cache.
- .github/workflows/pipeline.yml: linux/amd64, OCI labels, smoke опубликованного digest до подписи; исправлено замечание shellcheck.
- scripts/container_smoke.py: read-only hardening, понятные ошибки, реальный media smoke, SQLite/WAL/FK, runtime policy, произвольный SMOKE_IMAGE digest.
- scripts/image_policy.py (новый): независимая проверка APK floors, загруженной libxml2 и отсутствия packaging/build tools.
- scripts/media_smoke.py (новый): реальные image/GIF/H264/H265/MPEG4/VP9 conversions.
- scripts/image_security_report.py (новый): воспроизводимый построчный анализ 208 записей.
- deploy/install.sh: явный отказ на неподдерживаемом для первого выпуска non-amd64.
- tests/test_deployment.py: проверка отказа подписи ДО любых production mutations.
- .gitignore: все локальные audit/build artifacts reports/cicd исключены из Git.
- README.md, docs/CI_CD.md, docs/CI_CD_REPORT.md обновлены; добавлены docs/IMAGE_SECURITY.md, docs/IMAGE_VULNERABILITIES.csv, docs/THIRD_PARTY.md и этот отчёт.

Остальные pending CI/CD файлы предыдущего этапа сохранены, существующие tests не отключены. Старые SQLite в reports/load-test/audit, пользовательская data, backups и история Git не удалялись.

## Действия владельца

1. Review Dockerfile, workflow, updater и этот отчёт. Отдельно проверить ранее отслеживаемые reports/load-test/audit/*.sqlite3 перед расширением доступа к репозиторию; их не удаляли и не переоценивали как безопасные.
2. После явного разрешения — commit/push изменений. На GitHub разрешить Actions/GHCR package creation, защитить main и v-tags, сделать checks обязательным. Никаких SSH/Docker socket secrets в GitHub не добавлять. Для уведомлений по желанию — отдельные DEPLOY_NOTIFY_TOKEN/CHAT.
3. Дождаться зелёного первого pipeline. Получить image@sha256 из Summary publish, проверить GHCR package visibility и выполнить cosign verify на VPS согласно коду updater. До этой проверки сквозная подпись/registry permissions не считаются подтверждёнными.
4. Настроить Ubuntu amd64 VPS по SERVER_SETUP.md, выполнить installer вручную; сохранить существующие данные через Backup API и перенести ВСЮ data после остановки старого бота. Использовать read:packages credential на VPS.
5. Staging: отдельные data/token; реальный Telegram test photo/GIF/video, SIGTERM с активной задачей, systemd timer и rollback. Не держать ресурсоёмкий staging постоянно на 4 GB.
6. После staging и проверки совместимости schema — явное одобрение точного digest по DEPLOYMENT.md. Production health, файлы и историю проверить после обновления.

Автоматическая публикация первого артефакта ещё требует разрешённого push/Run workflow. Автоматическая установка на VPS всегда требует отдельного server-side approval; публикация образа не является одобрением установки.

Политика CI дополнительно усилена: CVE блокируются на HIGH/CRITICAL, а secrets исходников и обоих image scans — на ВСЕХ уровнях, включая MEDIUM. Проверки разделены, чтобы threshold CVE не скрывал credential finding. После этого изменения workflow снова прошёл actionlint, source secret scan — без находок.
