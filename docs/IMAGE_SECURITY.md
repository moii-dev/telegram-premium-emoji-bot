# Анализ и оптимизация Docker-образа — 25 октября 2026

## Результат

Исходный отчёт reports/cicd/trivy-image.json сохранён. Он содержит 208 HIGH/CRITICAL записей, 42 уникальные CVE, 33 бинарных пакета и 12 исходных пакетов. Это не 208 независимых ошибок: один CVE FFmpeg учитывается для девяти бинарных пакетов.

Финальный reports/cicd/trivy-release-all.json: 0 уязвимостей ВСЕХ уровней и 0 секретов. Просканированы 91 APK-пакет и 49 Python-пакетов; OS распознана как Wolfi, Python отдельно. .trivyignore.yaml остаётся пустым. ignore-unfixed не включён. Все 208 прежних записей отсутствуют: 196 закрыты актуальными версиями исходных пакетов, 12 относятся к удалённым из runtime исходным пакетам.

Размер по docker image inspect: 479 997 572 → 348 816 993 bytes; уменьшение 131 180 579 bytes, 27.33%. Число OS-пакетов: 292 → 91. Эти цифры относятся к конкретным локальным образам, не к ещё не опубликованному GHCR digest.

Полный построчный разбор всех 208 записей: IMAGE_VULNERABILITIES.csv. Поля: исходный бинарный и source package, CVE, версия/серьёзность до изменений, роль в приложении, отсутствие исправления в исходном Debian stable, reference fixed version в Debian sid, фактические версии после, решение, наличие CVE в финальном отчёте и первоисточник. Версии sid — только справка: пакеты sid не устанавливаются и не смешиваются с runtime.

## Решения по исходным пакетам

| Source | Записей | Происхождение/использование | Решение |
|---|---:|---|---|
| ffmpeg | 144 | FFmpeg и 8 libav/libsw*; GIF, MP4, WebM, VP9 | 7.1.5 → FFmpeg 9.0.2-r6; все 16 исходных CVE исправлены в 9.0.2, плюс патчи signed APK |
| util-linux | 36 | Базовые команды mount/nsenter и UUID/mount libraries | Команды исключены вместе с Debian base; остаются нужные libblkid/libmount/libuuid 2.42.4-r1, исправления до 2.42.4 включены |
| libxml2 | 8 | FFmpeg libavformat, раньше также bluray/SVG/LLVM | 2.9.14-based Debian → реально загруженная 2.15.4; проверяется ctypes и APK floor |
| cjson | 5 | FFmpeg librist network dependency | Не установлен; file/pipe-конвертация бота не использует librist |
| ncurses | 4 | Базовые terminal/readline tools/libraries | 6.6.20261024-r0; infocmp overflow исправлен начиная с 6.5-20251213 |
| libx11 | 3 | FFmpeg desktop support, прямого использования ботом нет | 1.8.14-r2; CVE исправлен в 1.8.14 |
| systemd | 2 | Ранее apt/device/audio dependency chain | Не установлен; контейнер не запускает systemd |
| tiff | 2 | Ранее GTK/FFmpeg dependency | Системный пакет не установлен; обработка JPEG/PNG/WebP остаётся в Pillow 13 wheel |
| acl | 1 | Ранее base passwd/file utilities | Не установлен; приложение не вызывает libacl pathname APIs |
| libsndfile | 1 | Ранее PulseAudio input/device chain | Не установлен; выходные Telegram WebM не содержат audio |
| libxrender | 1 | FFmpeg font/display dependency | 0.9.13-r0; исправление исходного overflow в 0.9.13 |
| perl | 1 | Базовый системный инструмент | Не установлен; бот не использует Perl |

FFmpeg остаётся пакетным, с поддержкой кодеков, фильтров и library dependency graph от поставщика. Некоторые X11/XML-библиотеки нужны этому бинарнику динамически: их сохранение в исправленных версиях безопаснее ручного удаления .so. Наличие дополнительных compiled protocols не меняет существующие file/pipe и format whitelists в VideoEmoji; дополнительных портов Compose нет.

## CVE-2026-6653

Debian package 2.12.7+dfsg+really2.9.14-... фактически основан на libxml2 2.9.14; сравнение только первой части 2.12.7 было бы ошибкой. Уязвимость касается xmlParseInternalSubset/entity resolution. Приложение само XML не принимает, однако libxml2 реально была динамической зависимостью libavformat, поэтому находка не исключалась по предположению об отсутствии вызовов.

Debian stable оставляет CVE без DSA; исправленный upstream код присутствует с 2.11.0, а Debian sid reference fixed version — 2.14.5+dfsg-0.1 из-за отката пакетной базы к 2.9.14. Ubuntu 24.04 содержит backport 2.9.14+dfsg-1.3ubuntu3.8. В выбранном финальном образе используется libxml2 2.15.4-r1: она также закрывает остальные семь исходных libxml2 CVE. Дополнительно проверяется значение xmlParserVersion в загруженной libxml2.so.16, а не только metapackage label.

Источники: https://security-tracker.debian.org/tracker/CVE-2026-6653 , https://ubuntu.com/security/CVE-2026-6653 , https://security-tracker.debian.org/tracker/source-package/libxml2 .

## Сравнение вариантов

- Debian bookworm не устраняет отсутствие security fixes для libxml2/FFmpeg. Простое apt upgrade исходного trixie образа не закрыло 208 записей.
- Ubuntu 24.04 + distro FFmpeg: 0 HIGH/CRITICAL по vendor priority, но 640 MEDIUM и 29 LOW (включая packaging tool findings), часть исходных FFmpeg CVE лишь переоценена. Этот вариант отвергнут, не объявлялся исправлением 208 CVE.
- Ubuntu 26.04 исследована: Python по умолчанию вне диапазона приложения, часть FFmpeg fixes требует ESM; не выбрана, платный ESM не подключался.
- Ubuntu 24.04 + source-built FFmpeg 9.0.2: официальный source SHA256 и GPG проверены, реально собран и прошёл media smoke. Однако retained base packages имеют ignored/needs-triage CVE, а свежий pip содержит уязвимые vendored components. Собственный native build создаёт дополнительную нагрузку на сопровождение; этот вариант не production input.
- Alpine не выбрана: musl потребовала бы перепроверки доступности/сборки ONNX Runtime, OpenCV, SciPy/Numba wheels. Wolfi использует glibc; установка всех locked Python dependencies прошла через --only-binary=:all:, без локальной компиляции Python-библиотек.
- Итог: free Wolfi base, закреплённый OCI digest; два stages с одинаковым ABI; подписанные APK; Python 3.12.15-r6, FFmpeg 9.0.2-r6, libxml2 2.15.4-r1. Нет pip/компиляторов в runtime. Удалены только необязательные bundled demo datasets scikit-image из НОВОГО build-stage venv (они содержали публичный sample JWT); пользовательские media/models не участвуют в сборке. API skimage.data не входит в runtime; локальный старый scripts/smoke_image.py использует этот demo dataset, вместо него для контейнера применяется media_smoke.py.

## Воспроизводимость

```bash
docker build --pull -t premium-ci:test .
python scripts/container_smoke.py
# Для локальной диагностики, из корня checkout (не монтируйте production secrets):
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$PWD/reports/cicd:/out" aquasec/trivy:0.76.1 image --format json --output /out/trivy-release-all.json --scanners vuln,secret --exit-code 1 premium-ci:test
python scripts/image_security_report.py
```

Последняя команда требует сохранённых baseline-packages.json, release-packages.json и debian-source-tracker.json из текущего аудита. Они остаются в локальном reports/cicd, исключённом из Git. Машинный отчёт не выводит найденные credentials в логи. В GitHub Actions сканирование запускается через pinned trivy-action; Docker socket production updater/scanner не передаётся.
