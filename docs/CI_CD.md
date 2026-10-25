# CI/CD

Workflow `.github/workflows/pipeline.yml`: PR, push main, v-теги и ручной запуск на доверенной ветке. Ruff, полный pytest, pip-audit, Trivy secrets/misconfiguration, Docker build --check, Compose config, сборка, Trivy HIGH/CRITICAL (включая unfixed), offline smoke с SQLite и FFmpeg. Любая ошибка блокирует публикацию. Production readiness проверяется только с отдельным staging-токеном: offline smoke не имитирует Telegram.

После CI build-push-action публикует sha-<commit> и имя ветки/тега в GHCR, с BuildKit cache, SBOM и provenance. После повторного сканирования опубликованного digest Cosign подписывает его через GitHub OIDC. Неподписанный образ updater отвергает. Digest находится в Summary задания publish. Workflow ничего не устанавливает на VPS.

В GitHub включите Actions и packages write для workflow; защитите main, теги v*, CODEOWNERS для workflows/deploy, обязательный checks, review и запрет force push. Для пакета GHCR дайте серверу read:packages. GITHUB_TOKEN используется только в publish. PR не получает registry/notification secrets. Не используйте pull_request_target с кодом PR.

Выпуск: после review и merge создайте `git tag v1.0.1`, затем `git push origin v1.0.1`. Для ручной публикации выберите pipeline → Run workflow → main. Проверьте результат и digest, затем подтвердите на VPS по DEPLOYMENT.md. Наличие тега не означает разрешение установки.

Actions закреплены SHA, версии перечислены в action-pins.json. Dependabot предлагает обновления. Зависимости обновляйте через uv pip compile requirements.txt --universal --python-version 3.12 --output-file requirements.lock; затем полный CI и staging. pip-audit и Trivy должны оставаться блокирующими. Временные исключения Trivy только в .trivyignore.yaml: CVE, issue, причина, владелец и expired_at; не исключайте секреты ради зелёного CI. Никакой автоматической очистки данных или backup.

Опциональные secrets DEPLOY_NOTIFY_TOKEN и DEPLOY_NOTIFY_CHAT — отдельный бот уведомлений, не основной BOT_TOKEN. Готовность уведомляется digest-ссылкой в registry; изменения доступны в GitHub commit/tag. Отсутствие уведомлений не блокирует публикацию.

## Образ первого релиза

Production теперь собирается на Wolfi/glibc в двух stages, без pip/build tools. Это не Alpine и не musl. Изменение не затрагивает /app/data, SQLite, очереди или app entrypoint. IMAGE_SECURITY.md содержит полный аудит 208 исходных записей; IMAGE_VULNERABILITIES.csv — построчную таблицу.

Container smoke дополнительно проверяет APK security floors, реально загруженную libxml2, отсутствие pip/компиляторов, read-only работу, реальные GIF/H264/H265/MPEG4/VP9 conversions и persistent SQLite/WAL. В publish тот же smoke запускается по точному GHCR digest ДО Cosign sign; неподписанный неготовый образ updater не примет. Образы linux/amd64, installer также проверяет amd64.

Репозиторий moii-dev/premium-bot приватный (проверено read-only). GHCR package может оставаться приватным; VPS использует read:packages credential. GitHub artifact-attestations не требуются: применяется бесплатный keyless Cosign с OIDC. Sigstore transparency records содержат identity workflow/commit даже для приватного репозитория; основной Telegram token туда не передаётся. Сам подписанный workflow ещё требуется впервые выполнить на GitHub после разрешённого push.

CVE gate остаётся HIGH/CRITICAL, включая unfixed. Отдельные secret gates исходников, локального образа и опубликованного digest блокируют ВСЕ severities. MEDIUM sample credentials не обходят секретную проверку через threshold уязвимостей.
