"""Summarize measured offline load-test evidence; standard library only."""

import csv
import itertools
import json
import math
import statistics
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1] / "reports" / "load-test"


def percentile(values, p):
    values = sorted(values)
    if not values:
        return None
    index = (len(values) - 1) * p / 100
    a, b = math.floor(index), math.ceil(index)
    return values[a] + (values[b] - values[a]) * (index - a)


def chart(name, title, series, xlabel="Время, с", ylabel="", labels=None):
    colors = ["#2563eb", "#e11d48", "#16a34a"]
    points = [p for _, values in series for p in values]
    xmax = max((p[0] for p in points), default=1) or 1
    ymax = max((p[1] for p in points), default=1) * 1.08 or 1
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="440" viewBox="0 0 1100 440">',
        '<rect width="1100" height="440" fill="white"/>',
        f'<text x="70" y="32" font-family="sans-serif" font-size="20">{escape(title)}</text>',
    ]
    for i in range(6):
        y = 350 - i * 56
        svg += [
            f'<path d="M70 {y}H1060" stroke="#e2e8f0"/>',
            f'<text x="10" y="{y + 5}" font-family="sans-serif" font-size="12">{ymax * i / 5:.1f}</text>',
        ]
        x = 70 + i * 198
        svg += [f'<text x="{x}" y="375" font-family="sans-serif" font-size="12">{xmax * i / 5:.0f}</text>']
    for n, (label, values) in enumerate(series):
        coords = " ".join(f"{70 + x / xmax * 990:.1f},{350 - y / ymax * 280:.1f}" for x, y in values)
        svg += [
            f'<polyline points="{coords}" fill="none" stroke="{colors[n % 3]}" stroke-width="1.6"/>',
            f'<text x="{70 + n * 290}" y="425" fill="{colors[n % 3]}" font-family="sans-serif" font-size="12">{escape(label)}</text>',
        ]
    svg += [
        f'<text x="500" y="400" font-family="sans-serif" font-size="13">{escape(xlabel)}</text>',
        f'<text x="70" y="55" font-family="sans-serif" font-size="12">{escape(ylabel)}</text>',
        "</svg>",
    ]
    (ROOT / name).write_text("\n".join(svg), encoding="utf-8")


def main():
    results = json.loads((ROOT / "results.json").read_text(encoding="utf-8"))
    metrics = list(csv.DictReader((ROOT / "metrics.csv").open()))
    stability = (
        json.loads((ROOT / "stability.json").read_text()) if (ROOT / "stability.json").exists() else {}
    )
    summaries, tasks = [], []
    for result in results:
        rows = result["tasks"]
        good = [r for r in rows if r["status"] == "COMPLETED"]
        waits = [r["started_at"] - r["created_at"] for r in good]
        runs = [r["finished_at"] - r["started_at"] for r in good]
        end_to_end = [r["finished_at"] - r["created_at"] for r in good]
        samples = [m for m in metrics if m["scenario"] == result["name"]]
        summary = {
            "scenario": result["name"],
            "users": len(rows),
            "success": len(good),
            "errors": sum(r["status"] == "FAILED" for r in rows),
            "cancelled": sum(r["status"] == "CANCELLED" for r in rows),
            "rejected": result["rejected"],
            "elapsed_s": result["elapsed"],
            "wait_mean": statistics.mean(waits) if waits else None,
            "ram_mb": max((float(m["ram_mb"]) for m in samples), default=0),
            "cpu_pct": max((float(m["cpu_pct"]) for m in samples), default=0),
            "tasks_per_min": len(good) / result["elapsed"] * 60,
        }
        for label, values in [("wait", waits), ("run", runs), ("total", end_to_end)]:
            for p in (50, 95, 99):
                summary[f"{label}_p{p}"] = percentile(values, p)
        summaries.append(summary)
        for r in rows:
            tasks.append(
                {
                    "scenario": result["name"],
                    "id": r["id"],
                    "type": r["task_type"],
                    "status": r["status"],
                    "wait_s": r["started_at"] - r["created_at"] if r["started_at"] else None,
                    "processing_s": r["finished_at"] - r["started_at"]
                    if r["started_at"] and r["finished_at"] and r["status"] != "CANCELLED"
                    else None,
                    "created_at": r["created_at"],
                    "started_at": r["started_at"],
                    "finished_at": r["finished_at"],
                    "error": r["error_message"],
                }
            )
    for filename, rows in [("summary.csv", summaries), ("tasks.csv", tasks)]:
        with (ROOT / filename).open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
    for filename, title, col, units in [
        ("cpu.svg", "CPU тестового контейнера", "cpu_pct", "% одного ядра; 200% = 2 CPU"),
        (
            "ram.svg",
            "Память тестового контейнера",
            "ram_mb",
            "МиБ, cgroup memory.current, включая файловый кеш",
        ),
        ("queue.svg", "Очередь и выполняющиеся задачи", "queue", "Задачи"),
    ]:
        series = [(col, [(float(m["elapsed_s"]), float(m[col])) for m in metrics])]
        if col == "queue":
            series.append(("Выполняются", [(float(m["elapsed_s"]), float(m["running"])) for m in metrics]))
        chart(filename, title, series, ylabel=units)
    chart(
        "wait.svg",
        "Ожидание задач в порядке постановки",
        [("Ожидание", [(i + 1, t["wait_s"]) for i, t in enumerate(tasks) if t["wait_s"] is not None])],
        xlabel="Номер задачи в нагрузочных сериях",
        ylabel="Секунды",
    )
    through = []
    for i, m in enumerate(metrics):
        older = metrics[max(0, i - 10)]
        dt = float(m["elapsed_s"]) - float(older["elapsed_s"])
        through.append(
            (float(m["elapsed_s"]), (int(m["completed"]) - int(older["completed"])) / dt * 60 if dt else 0)
        )
    chart(
        "throughput.svg",
        "Пропускная способность очереди",
        [("Завершённые задачи/мин, окно до 10 интервалов", through)],
        ylabel="Задач в минуту; импорт = 1 задача",
    )
    (ROOT / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
    write_report(summaries, tasks, metrics, stability)
    print(json.dumps(summaries, indent=2))
    print("STABILITY", stability)


def write_report(summaries, tasks, metrics, stability):
    by_name = {s["scenario"]: s for s in summaries}
    good = [t for t in tasks if t["status"] == "COMPLETED"]
    waits = [t["wait_s"] for t in good]
    cpu = max(float(m["cpu_pct"]) for m in metrics)
    ram = max(float(m["ram_mb"]) for m in metrics)
    intervals = [float(b["timestamp"]) - float(a["timestamp"]) for a, b in itertools.pairwise(metrics)]
    cadence = [d for d in intervals if d < 5]
    host = list(csv.DictReader((ROOT / "host-memory.csv").open()))
    audit = json.loads((ROOT / "audit.json").read_text()) if (ROOT / "audit.json").exists() else {}
    first = by_name["photo_100"]
    total_s = sum(s["elapsed_s"] for s in summaries)
    lines = [
        "# Нагрузочное тестирование CreatePremiumEmojiBot",
        "",
        "Дата: 24 октября 2026, Москва. Все числа ниже получены из локального изолированного прогона.",
        "",
        "## Результат",
        "",
        "| Показатель | Результат |",
        "|---|---|",
        "| Максимальное количество пользователей в одном одновременном всплеске | 100 |",
        f"| Успешных задач в нагрузочных сериях | {len(good)} |",
        f"| Ошибок в нагрузочных сериях, включая первоначальный сбой тестового окружения | {sum(t['status'] == 'FAILED' for t in tasks)} |",
        f"| Прервано защитой памяти в дополнительном профиле | {sum(t['status'] == 'CANCELLED' for t in tasks)} |",
        f"| Отказов приёма в нагрузочных сериях | {sum(s['rejected'] for s in summaries)} |",
        f"| Среднее время ожидания, все нагрузочные серии | {statistics.mean(waits):.2f} с |",
        f"| P95 ожидания, все нагрузочные серии | {percentile(waits, 95):.2f} с |",
        f"| Максимальная RAM тестового контейнера, включая кеш | {ram:.1f} МиБ |",
        f"| Максимальная загрузка CPU, усреднение по интервалу | {cpu:.1f}% одного ядра ({cpu / 2:.1f}% двух CPU) |",
        f"| Задач в минуту, все серии; импорт считается одной задачей | {len(good) / total_s * 60:.2f} |",
        f"| Фото в минуту, серия 100 пользователей | {first['tasks_per_min']:.1f} |",
        "| Рекомендуемый стартовый VPS | 2 vCPU / 4 ГиБ; подробные ограничения ниже |",
        "",
        "## Изоляция и методика",
        "",
        (
            "Рабочий premiumbot-bot-1 оставлен запущенным. Перед тестом проверены docker info, compose ps, "
            "stats и последние 100 строк журналов; polling исправен. Docker VM: 4 CPU, 3,827 ГиБ. "
            "Рабочий контейнер: лимит 2 CPU/3 ГиБ, исходно около 319 МиБ. Windows: 16 ГиБ, свободно 2154 МиБ. "
            "DOCKER_DIAGNOSTICS.md прочитан. Системные компоненты не изменялись."
        ),
        "",
        (
            "Отдельный Compose project premiumbot-loadtest; тестовый контейнер 2 CPU/2 ГиБ, pids_limit=96, "
            "network_mode=none, файловая система образа read-only. Доступны только scripts:ro и reports/load-test:rw. "
            "Рабочий том premiumbot_bot-data и .env не подключены; токен фиктивный, Bot/HTTP-клиент не создаётся, "
            "polling отсутствует. Модель u2net скопирована в тестовый каталог. Локальный Telegram-адаптер заменяет "
            "скачивание, загрузку, публикацию и уведомления; вызовов Telegram API нет."
        ),
        "",
        (
            "Использованы настоящие TaskQueueManager, SQLite, EmojiService, cpu_worker, StickerConverter, "
            "BatchProcessor и VideoEmoji с FFmpeg/FFprobe из рабочего образа premiumbot-bot. "
            "Сохранены штатные настройки: очередь 100, до 3 задач на пользователя, 2 лёгких и 1 тяжёлый слот, "
            "по 1 GIF/видео/импорту, старение приоритетов 60 с, минимум 512 МиБ доступной RAM и 1024 МиБ диска. "
            "Нагрузка ставится всплеском до начала dispatch, каждый запрос от отдельного тестового пользователя. "
            "Ожидание = started_at-created_at; обработка = finished_at-started_at. Перцентили линейно интерполированы; "
            "P99 малых выборок имеет ограниченную статистическую ценность."
        ),
        "",
        (
            "Медиа: 120 разных JPEG 1920×1080 (детерминированная текстура и фигура), GIF 480×360 с 45 кадрами "
            "и MP4 H.264 1280×720/30 FPS/3 с. Это настоящие локальные медиафайлы синтетического содержания. "
            "Фото проходят стандартный crop без удаления фона, кеш обходится уникальными байтами каждого задания. "
            "Каждый PNG проверен на 100×100; каждый WebM проверен настоящим FFprobe: VP9, 100×100, ≤3 с, "
            "≤30 FPS, без аудио, ≤256 КиБ. Дополнительный профиль u2net, если завершён, указан отдельной строкой remove_bg_3. "
            "Импорты состоят из статических стикеров; TGS и видеостикеры в больших импортах не профилировались."
        ),
        "",
        "## Нагрузочные серии",
        "",
        (
            "Время — секунды. RAM — максимум выборок cgroup memory.current, включая файловый кеш; "
            "CPU 200% соответствует двум полностью занятым ядрам. Импорт — одна задача очереди, внутри N конвертаций."
        ),
        "",
        "| Серия | Успех / ошибки / отменено | Вся серия, с | Ожидание P50/P95/P99, с | Обработка P50/P95/P99, с | RAM, МиБ | CPU, % | Задач/мин |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        wait_text = "/".join(
            "—" if s[f"wait_p{p}"] is None else f"{s[f'wait_p{p}']:.2f}" for p in (50, 95, 99)
        )
        run_text = "/".join("—" if s[f"run_p{p}"] is None else f"{s[f'run_p{p}']:.2f}" for p in (50, 95, 99))
        lines.append(
            f"| {s['scenario']} | {s['success']}/{s['errors']}/{s['cancelled']} | {s['elapsed_s']:.2f} | "
            f"{wait_text} | {run_text} | "
            f"{s['ram_mb']:.1f} | {s['cpu_pct']:.1f} | {s['tasks_per_min']:.2f} |"
        )
    mixed = [t for t in tasks if t["scenario"] == "mixed"]
    if mixed:
        epoch = min(t["created_at"] for t in mixed)
        lines += [
            "",
            "## Приоритеты и импорты",
            "",
            (
                "Смешанный всплеск: 20 фото, 10 GIF, 5 видео, 2 импорта по 50 стикеров. "
                "Импорты поставлены первыми, затем видео/GIF, затем фото. Отсчёт — от постановки первой задачи."
            ),
            "",
            "| Тип | Задач | Первый запуск, с | Последнее завершение, с | P95 ожидания, с |",
            "|---|---:|---:|---:|---:|",
        ]
        for kind in ("PHOTO", "GIF", "VIDEO", "STICKER_PACK"):
            group = [t for t in mixed if t["type"] == kind]
            lines.append(
                f"| {kind} | {len(group)} | {min(t['started_at'] for t in group) - epoch:.2f} | "
                f"{max(t['finished_at'] for t in group) - epoch:.2f} | "
                f"{percentile([t['wait_s'] for t in group], 95):.2f} |"
            )
        lines += [
            "",
            (
                "Фото обслуживаются в двух лёгких слотах независимо от одного тяжёлого. "
                "В конечной смешанной серии оба импорта дошли до завершения. Приоритет и старение "
                "дополнительно проверены контролируемым pytest-сценарием. Длительная бесконечная подача "
                "новых задач не воспроизводилась, поэтому отсутствие голодания при любой входящей нагрузке "
                "из этого прогона не следует. Порядок импортных элементов проверен по последовательности "
                "сохранённых локальных upload ID; полнота, уникальность и восстановление — в audit.json и stability.json."
            ),
        ]
    lines += [
        "",
        "## Ожидание и оценка VPS",
        "",
        "| Одновременных пользователей, по 1 фото | Среднее ожидание, с | P95 ожидания, с | P95 до результата, с |",
        "|---:|---:|---:|---:|",
    ]
    for n in (10, 50, 100):
        s = by_name[f"photo_{n}"]
        lines.append(f"| {n} | {s['wait_mean']:.2f} | {s['wait_p95']:.2f} | {s['total_p95']:.2f} |")
    lines += [
        "",
        (
            f"Экстраполяция серии 100 фото: {first['tasks_per_min'] * 60:.0f} фото/час. "
            "Это кратковременная локальная вычислительная пропускная способность, а не часовой soak-тест "
            "и не гарантированная производительность VPS. Для GIF/видео/импортов нужно использовать собственные строки таблицы; "
            "одна импортная задача существенно тяжелее одной фотографии. Основная CPU-нагрузка — запуск отдельных "
            "Python/OpenCV процессов, декодирование/масштабирование JPEG, VP9-кодирование и ONNX при удалении фона. "
            "Импорт удерживает единственный тяжёлый слот на весь набор, поэтому существенно увеличивает задержки других тяжёлых задач."
        ),
        "",
        (
            "Профиль обычных фото/GIF/видео и статических импортов помещается даже в тестовый лимит 2 ГиБ. "
            "Следовательно, 2 vCPU/3 ГиБ выглядит достаточным стартовым вариантом для такого состава операций, "
            "но ровно лимит 3 ГиБ отдельным сравнительным прогоном не измерялся. Для эксплуатации с удалением фона "
            "и запасом под ОС предварительно предпочтительнее 4 ГиБ. Полная inference u2net не завершилась "
            "из-за защитного порога памяти Windows, поэтому достаточность 3 или 4 ГиБ для неё этим прогоном не подтверждена. "
            "Увеличение RAM само по себе не ускоряет CPU-обработку. "
            "Одновременное удаление фона двумя тяжёлыми задачами не проверялось; max_heavy_tasks=1 следует сохранить."
        ),
        "",
        (
            "1000–10000 зарегистрированных пользователей не определяют требуемый сервер: важны запросы в час, "
            "размеры/сложность медиа и доля импортов/удаления фона. При равномерных 10000 простых фото в сутки "
            "получается около 417 запросов/час; при одном всплеске 10000 задач текущая очередь примет максимум 100 "
            "активных задач, остальные получат отказ. Планировать рабочую нагрузку разумно с запасом относительно "
            "измеренного максимума и подтвердить её на выбранном VPS. Задержки сети, Telegram rate limits, "
            "публикации и реальная пользовательская смесь могут заметно снизить итоговую скорость."
        ),
        "",
        "## Стабильность",
        "",
        (
            "Контролируемая нехватка RAM/диска моделировалась через ресурсные проверки, без исчерпания ресурсов компьютера. "
            "Перезапуск означает корректное закрытие и пересоздание тестового диспетчера с чтением той же SQLite; "
            "аварийное отключение питания не моделировалось. Позже отдельный профиль u2net был остановлен защитой памяти."
        ),
        "",
        "| Проверка | Результат |",
        "|---|---|",
    ]
    for key, value in stability.items():
        lines.append(f"| {key} | {value} |")
    for key, value in audit.items():
        if key != "import_payloads":
            lines.append(f"| {key} | {value} |")
    lines += [
        "",
        (
            "Дополнительно: 21 существующий pytest-тест в test_task_queue.py, test_queue_import.py, "
            "test_queue_processes.py, test_queue_dispatch.py прошёл за 11,83 с. Проверена маршрутизация настоящих "
            "Update, дедупликация, отмена, очистка дочерних процессов, тайм-ауты, retry/fence, приоритеты и старение. "
            "Первый pytest в песочнице не выдал результат и был прерван; успешный запуск выполнен вне песочницы. "
            "Отказ 101-й задачи проверяется отдельно; намеренные CANCELLED/FAILED в stability не являются ошибками нагрузки."
        ),
        "",
        "## Исправление тестового окружения",
        "",
        (
            "В первоначальной дополнительной серии u2net три задачи не запустились: Numba/PyMatting "
            "не имел доступного каталога кеша при read-only rootfs. Исправлен тестовый Compose: "
            "NUMBA_CACHE_DIR=/bench/data/numba-cache, XDG_CACHE_HOME=/bench/data/cache. "
            "Повтор выполнен отдельно; первоначальные ошибки сохранены в results-initial.json и строке "
            "remove_bg_3_initial_readonly_failure. Рабочий контейнер не изменялся. "
            "Повтор остановлен защитой при 532 МиБ свободной RAM Windows (порог 600 МиБ), без OOM контейнера; "
            "полноценного замера удаления фона нет. Три незавершённые задачи сохранены в aborted-background.json "
            "и затем помечены CANCELLED; строка remove_bg_3_retry_aborted не является завершённой нагрузочной серией. "
            "Её elapsed — время до последней выборки, а не время конвертации. Оставшийся после остановки один "
            "scratch-каталог безопасно очищен только после подтверждения остановки обоих тестовых контейнеров; "
            "abort-cleanup.json подтверждает пустой scratch. Повторный аудит после очистки прошёл. "
            "Начальные ошибки не скрыты из общего счётчика. Для полного u2net-замера нужен больший свободный запас RAM хоста."
        ),
        "",
        "## Мониторинг и артефакты",
        "",
        (
            f"CSV содержит {len(metrics)} выборок. Интервал внутри прогонов: средний {statistics.mean(cadence):.2f} с, "
            f"максимальный {max(cadence):.2f} с; из-за I/O встречаются интервалы больше целевых 1–2 с. "
            f"Разрыв с учётом диагностики и отдельного повторного запуска — до {max(intervals):.2f} с. "
            "Пики между выборками могли быть пропущены. CPU считается по cgroup cpu.stat для всего контейнера "
            "с дочерними процессами. Размер данных и свободный диск измеряются в тестовом каталоге. "
            f"Минимум свободной RAM Windows в host-memory.csv: {min(float(h['free_mb']) for h in host):.0f} МиБ; "
            "охранный порог остановки только теста — 600 МиБ."
        ),
        "",
        "- [CPU](cpu.svg), [RAM](ram.svg), [очередь](queue.svg), [ожидание](wait.svg), [пропускная способность](throughput.svg).",
        "- metrics.csv — мониторинг; host-memory.csv — RAM Windows; tasks.csv — времена задач.",
        "- summary.csv / summary.json — агрегаты; results.json — исходные строки нагрузочных задач.",
        "- stability.json / audit.json — контрольные проверки; container.log — журнал теста.",
        "- data/loadtest.sqlite3 — только тестовая база; media/ — тестовые файлы; models/ — копия модели. Эти каталоги исключены из Git.",
        "",
        (
            "Повторный запуск: архивировать reports/load-test, затем выполнить scripts/run-load-test.ps1. "
            "После основного прогона выполнить дополнительный аудит: "
            "`docker compose -f compose.load-test.yml run --rm --entrypoint python bench -m scripts.load_test_audit`, "
            "затем `python scripts/load_test_report.py`. Нельзя подключать рабочую базу или запускать бот вместо benchmark entrypoint."
        ),
        "",
        "## Ограничения вывода",
        "",
        (
            "Один проход каждой нагрузки, один аппаратный стенд Windows/WSL, общий Docker VM с живым ботом, "
            "bind mount Windows, искусственные медиа и мгновенный локальный транспорт. Файловый I/O на VPS "
            "может быть быстрее, CPU и сеть — отличаться в обе стороны. Тест измеряет очередь и вычислительную "
            "обработку, а не полную производственную задержку Telegram. Для обоснования перехода к 10000 "
            "пользователей нужен замер реального распределения запросов и повтор на VPS. Пользовательские данные "
            "не использовались, рабочие наборы Telegram не изменялись."
        ),
    ]
    (ROOT / "LOAD_TEST_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
