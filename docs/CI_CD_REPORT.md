# Исторический отчёт первого этапа

Блокеры ниже устранены последующим этапом. Актуальные результаты: [RELEASE_READINESS.md](RELEASE_READINESS.md), анализ: [IMAGE_SECURITY.md](IMAGE_SECURITY.md).

# Итог реализации CI/CD

Статус: инфраструктура подготовлена локально; production-релиз ЗАБЛОКИРОВАН уязвимостями системных пакетов. На VPS не подключались, deployment/публикация/push не выполнялись. Пользовательские данные и Git history не изменялись.

## Реализовано

- Единый pipeline: Ruff, pytest, pip-audit, Trivy secrets/misconfig, Compose config, Dockerfile build checks, BuildKit build/cache, scan и offline container smoke.
- GHCR: SHA/tag версии, SBOM/provenance, повторный scan точного опубликованного digest перед Cosign OIDC подписью. GITHUB_TOKEN scoped по job; Actions SHA-pinned, Dependabot.
- Production Compose: non-root, read-only rootfs, cap_drop, no-new-privileges, resource/log limits, persistent /app/data, no inbound ports.
- Readiness: heartbeat event loop, SQLite SELECT, scheduler, Telegram getMe; stale/failed процесс не считается ready. Экземпляр бота блокируется flock на shared data. Queue получает 30 секунд на завершение до cancellation; существующая durable recovery сохранена.
- Pull updater: systemd service/timer, локальное root-only одобрение точного digest, проверка Cosign workflow identity, flock против параллельности, журнал pending против повторного запуска после аварии, история в backup/result.json.
- Backup: свободное место, SQLite Backup API, integrity_check, foreign_key_check, полный архив data после остановки writer. Никаких удаления media/backup и Docker prune.
- Rollback возвращает предыдущий digest и НЕ восстанавливает старую базу. Неудачный rollback блокирует автоматизацию. Breaking migrations требуют ручного плана; совместимость подтверждает оператор.
- Необязательные уведомления отдельным Telegram-токеном в CI и на сервере. Одобрение выполняется серверным файлом, без Telegram-кнопок и SSH из Actions.
- Идемпотентный Ubuntu installer и раздельные production/staging data/token/config.

## Фактически выполнено

- Ruff: PASS. git diff --check: PASS.
- YAML workflow/Compose parsing, bash -n installer: PASS (Linux).
- docker build --check: PASS, без предупреждений.
- Docker build исходного и обновлённого образа с Pillow 13.0.0: PASS.
- Compose config --quiet production: PASS, с .env.example, без реального токена.
- Полный pytest в Linux на обновлённом образе: 220 passed, 87.85 s. Дополнительный финальный прогон tests/test_deployment.py: 9 passed. Windows-попытка полного прогона была прервана после ошибок временного каталога; она не считается успешной.
- Container smoke на обновлённом образе: PASS. UID 10001, FFmpeg, реальная SQLite/WAL, integrity и история после пересоздания контейнера; тестовый пользовательский файл сохранён. Удалён только уникальный тестовый volume.
- Unit simulation updater: backup/WAL/media, image success, failed release/rollback, failed rollback/manual marker, insufficient disk, incompatible migration, wrong registry/tag rejection, concurrent flock/interrupted deployment. PASS. Это симуляция команд Docker, не реальный VPS rollout.
- pip-audit после Pillow 13: PASS, No known vulnerabilities found. До обновления находил 37 advisories Pillow 12.3.
- Trivy source secrets/misconfig: PASS, 0 блокирующих находок; локальные .env/data/reports исключены. Это проверка рабочего кода, НЕ полная проверка Git history.
- Trivy updated image: FAIL — 207 HIGH, 1 CRITICAL, исправленные версии не указаны для всех 208 записей (одна CVE может учитываться для нескольких пакетов). Python уязвимости Pillow устранены. Локальный машинный отчёт reports/cicd/trivy-image.json исключён из Git. Исключения не добавлены, ignore-unfixed не включён.

Критическая находка: [('libxml2', 'CVE-2026-6653')].

## Изменённые файлы

.dockerignore, .gitignore, Dockerfile, README.md, requirements.txt, requirements.lock, bot/__main__.py, services/task_queue.py.

## Новые файлы

.github/workflows/pipeline.yml; .github/dependabot.yml; .trivyignore.yaml; action-pins.json; deploy/__init__.py; deploy/compose.yml; deploy/updater.py; deploy/install.sh; services/runtime_health.py; scripts/container_smoke.py; tests/test_deployment.py; docs/AUDIT.md; docs/CI_CD.md; docs/DEPLOYMENT.md; docs/SERVER_SETUP.md; docs/SECURITY.md; docs/BACKUP_RESTORE.md; docs/ROLLBACK.md; docs/CI_CD_REPORT.md.

## До первого production

1. Устранить блокирующие Trivy findings: проверить Debian security tracker/FFmpeg advisories и выбрать поддерживаемый исправленный base/package set, затем повторить сборку/scan/тесты. Не обходить gate широким исключением. Автоматически получить отсутствующие upstream fixes невозможно.
2. Отдельно исследовать уже отслеживаемые SQLite в reports/load-test/audit; при необходимости согласовать очистку/ротацию. Ничего из истории не удалено.
3. Review/commit/push изменений; включить branch/tag protections и Actions/GHCR permissions. Настоящий GitHub runner, OIDC подпись и registry verification ещё не проверены сквозным выпуском.
4. Подготовить Ubuntu по SERVER_SETUP.md, установить Docker/Compose/Cosign. Выполнить sudo bash deploy/install.sh moii-dev/premium-bot production.
5. Владелец останавливает прежнего бота, делает проверенный backup, переносит существующую data целиком; проверяет владельца UID 10001 и app.env (600). Ни один production-файл installer не удаляет.
6. GHCR read-only login на сервере, отдельный staging BOT_TOKEN. Проверить реальное создание emoji/GIF/video, SIGTERM с активной задачей, systemd timer/lock, release signature и реальный rollback в staging. На 4 GB staging после проверки остановить.
7. Дождаться полностью зелёного pipeline; вручную одобрить digest по DEPLOYMENT.md и проверить current.json, Compose ps, логи и данные. До этого production readiness не заявляется.

## Справочные первоисточники

- https://github.com/docker/build-push-action
- https://github.com/sigstore/cosign
- https://docs.docker.com/engine/install/ubuntu/
- https://github.com/aquasecurity/trivy

Production approval — локальная root-only запись, таймер автоматически применяет её каждые ~5 минут. Это не удалённый approvals dashboard: оператор сам копирует проверенный digest из GitHub Summary. Такой процесс не предоставляет GitHub или Codex доступ к серверу.
