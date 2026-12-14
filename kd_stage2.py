#!/usr/bin/env python3
r"""
ЭТАП 2. Состояние архива на диске: папки и файлы против структуры УНФ.

Скрипт ТОЛЬКО ЧИТАЕТ: архив на диске не изменяется, файлы не переносятся и не
переименовываются. Результат — один Excel-отчёт.

Что делает:
  1. Читает структуру УНФ (универсальный отчёт, группа «Товары», только действующие изделия).
  2. Обходит архив на диске (ARCHIVE_ROOT в kd_local.py или ключ --root).
  3. ПАПКИ. Сопоставляет каждую папку диска с группой УНФ по уровням, сверху вниз:
       совпадает / отличается регистром или пробелами / отличается символами (ё/е,
       латиница вместо кириллицы, ×/х) / отличается знаками препинания / нет в структуре /
       неоднозначно. Для лишних папок даёт подсказку (опечатка, такое имя есть в другом месте).
     Показывает дубли папок на диске и папки, которые по структуре нужны, но не созданы.
  4. ФАЙЛЫ (если не задан --folders-only). Изделие определяется только по коду НФ-XXXXXXXX:
       не на своём месте / нет кода (с подсказкой, какие позиции подходят) / несколько
       разных кодов / код не найден в УНФ / формат имени файла. Артикул и название — только
       подсказки для переименования.
  5. Дубли по коду (один код в нескольких файлах), с проверкой содержимого по ключу --hash.

Использование:
  python kd_stage2.py                      # папки и файлы
  python kd_stage2.py --folders-only       # только состояние структуры папок (быстрее)
  python kd_stage2.py --hash               # сверять содержимое дублей по SHA-256 (долго на сети)
  python kd_stage2.py --root "D:\Копия архива"

Отчёт: reports\archive_state_<дата_время>.xlsx. Журнал запусков: logs\kd_run.log.
"""

import argparse
import hashlib
import sys
import time
import traceback
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import openpyxl

from kd_common import ARCHIVE_ROOT, REPORT_DIR, ROOT_GROUP_NAME, UNF_REPORT, log
from kd_disk import long_path, scan_archive
from kd_match import (ROOT_LABEL, STATUS_AMBIG, STATUS_CASE, STATUS_CHARS, STATUS_INSIDE, STATUS_NONE,
                      STATUS_OK, STATUS_PUNCT, NameSuggester, analyze_folders, build_expected, classify_files)
from kd_stage1 import build_scope, group_metrics, write_summary, write_table
from kd_unf import ERR, INFO, WARN, UnfFormatError, read_unf

STATUS_SEVERITY = {
    STATUS_OK: "",
    STATUS_CASE: WARN, STATUS_CHARS: WARN, STATUS_PUNCT: WARN,
    STATUS_NONE: ERR, STATUS_AMBIG: ERR,
    STATUS_INSIDE: INFO,
}
SEVERITY_ORDER = {ERR: 0, WARN: 1, INFO: 2, "": 3}


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duplicate_rows(by_code, scope, root: Path, use_hash: bool) -> list:
    """Один код в нескольких файлах: по строке на файл."""
    rows = []
    group_no = 0
    for code in sorted(by_code):
        files = by_code[code]
        if len(files) < 2:
            continue
        group_no += 1
        folders = {f.folder for f in files}
        kind = "разные папки" if len(folders) > 1 else "одна папка"
        sizes = {f.size for f in files}
        if len(sizes) > 1:
            content = "размеры разные: версии отличаются"
        elif use_hash:
            hashes = set()
            for f in files:
                try:
                    hashes.add(sha256_of(long_path(root / f.folder / f.name)))
                except OSError:
                    hashes.add(None)
            content = ("одинаковое содержимое (SHA-256)" if len(hashes) == 1 and None not in hashes
                       else "содержимое разное или не прочитано")
        else:
            content = "размер одинаковый; содержимое не проверялось (ключ --hash)"
        expected = ROOT_LABEL
        if code in scope:
            expected = "/".join(scope[code][1]) or ROOT_LABEL
        for f in sorted(files, key=lambda x: (x.folder, x.name)):
            rows.append([group_no, code, kind, content, f.folder or ROOT_LABEL, f.name,
                         round(f.size / 1024), fmt_time(f.mtime),
                         expected if code in scope else "вне области работы"])
    return rows


def branch_rows(folder_info, findings, files) -> list:
    """Сводка по верхним папкам архива."""
    def top(path: str) -> str:
        return path.split("/")[0] if path else "(файлы в корне)"

    stat = defaultdict(Counter)
    for path, info in folder_info.items():
        t = top(path)
        stat[t]["подпапок"] += 1
        if info.status in (STATUS_NONE, STATUS_INSIDE, STATUS_AMBIG):
            stat[t]["не из структуры"] += 1
        elif info.status != STATUS_OK:
            stat[t]["с отличиями в имени"] += 1
        if info.dup_note:
            stat[t]["дубли папок"] += 1
    for f in files:
        stat[top(f.folder)]["файлов"] += 1
    for item in findings:
        if item.kind == "файл не на своём месте":
            stat[top(item.file.folder)]["не на месте"] += 1
        elif item.kind == "нет кода НФ":
            stat[top(item.file.folder)]["без кода"] += 1

    rows = []
    for name in sorted(stat, key=str.casefold):
        s = stat[name]
        top_info = folder_info.get(name)
        rows.append([name, top_info.status if top_info else "", s["подпапок"], s["не из структуры"],
                     s["с отличиями в имени"], s["дубли папок"], s["файлов"], s["не на месте"], s["без кода"]])
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Этап 2: архив на диске против структуры УНФ (только чтение)")
    parser.add_argument("--unf", type=Path, default=UNF_REPORT, help="выгрузка универсального отчёта УНФ")
    parser.add_argument("--root", type=Path, default=Path(ARCHIVE_ROOT), help="корень архива на диске")
    parser.add_argument("--out", type=Path, default=REPORT_DIR, help="папка для отчёта")
    parser.add_argument("--folders-only", action="store_true", help="проверять только папки, без анализа файлов")
    parser.add_argument("--hash", action="store_true", help="сверять содержимое дублей по SHA-256 (долго)")
    args = parser.parse_args(argv)

    start = time.monotonic()
    if not args.unf.exists():
        log(f"Ошибка: выгрузка не найдена: {args.unf}")
        return 1
    if not args.root.exists():
        log(f"Ошибка: папка архива не найдена: {args.root}. "
            "Задайте ARCHIVE_ROOT в kd_local.py или укажите --root.")
        return 1

    log(f"=== Этап 2. Структура УНФ: {args.unf}")
    tree = read_unf(args.unf)
    root_codes, scope = build_scope(tree)
    metrics = group_metrics(tree, scope)
    exp = build_expected(tree, scope, root_codes, metrics)
    log(f"По структуре нужны папки для групп: {len(exp.groups)}; действующих изделий: "
        f"{sum(1 for n, _p in scope.values() if not n.is_group)}")

    log(f"Обхожу архив: {args.root}")
    t0 = time.monotonic()
    scan = scan_archive(args.root)
    log(f"Найдено папок: {len(scan.folders)}, файлов: {len(scan.files)} "
        f"(обход {round(time.monotonic() - t0, 1)} сек.); исключено папок: {len(scan.excluded)}; "
        f"ошибок чтения: {len(scan.errors)}")
    if not scan.folders and not scan.files:
        log("В архиве нет ни папок, ни файлов — проверьте путь. Отчёт не создан.")
        return 1

    folder_info, collisions, missing = analyze_folders(scan.folders, scan.files, exp)
    folder_stats = Counter(i.status for i in folder_info.values())

    findings, file_stats, by_code = [], Counter(), {}
    if not args.folders_only:
        log("Проверяю файлы (для файлов без кода ищу подходящие позиции)")
        findings, file_stats, by_code = classify_files(scan.files, tree, scope, root_codes, exp,
                                                       folder_info, NameSuggester(scope), root=args.root)
    dup_rows = duplicate_rows(by_code, scope, args.root, args.hash) if by_code else []

    # --- Листы отчёта ---
    folder_rows = []
    for path in sorted(folder_info, key=str.casefold):
        i = folder_info[path]
        group_path = "/".join(exp.groups[i.codes[0]].parts) if len(i.codes) == 1 else ""
        severity = ERR if i.dup_note else STATUS_SEVERITY[i.status]
        details = "; ".join(x for x in (i.detail, i.dup_note) if x)
        folder_rows.append([severity, path, path.count("/") + 1, i.status, group_path,
                            i.codes[0] if len(i.codes) == 1 else "", i.files_direct, i.files_total,
                            details, i.suggestion])
    folder_rows.sort(key=lambda r: (SEVERITY_ORDER[r[0]], r[1].casefold()))

    missing_rows = sorted(([ "/".join(g.parts), g.direct, g.total, g.code] for g in missing),
                          key=lambda r: r[0].casefold())

    # Лист «Предложения по папкам» (ТЗ 9.2): папки диска, которым программа предлагает
    # соответствие группе УНФ. Пользователь выбирает вариант в колонке «Выбор» (имя + код)
    # или вводит своё; подтверждённый выбор применяет этап 3.
    # Папки диска, попавшие в список проблемных, сверяем на «пустоту по данным архива».
    # «Пуста по данным» = во всём поддереве нет ни одного архива (.7z/.rar/.zip), которые
    # и являются данными архива КД (решение №24). Прочее (не-архивы, пустые подпапки) не считается.
    def _is_empty_by_archives(folder_path: str) -> bool:
        prefix = folder_path + "/"
        for f in scan.files:
            if f.folder == folder_path or f.folder.startswith(prefix):
                if f.is_archive:
                    return False
        return True

    proposal_rows = []
    for path in sorted(folder_info, key=str.casefold):
        i = folder_info[path]
        cands = getattr(i, "candidates", None) or []
        # только папки, требующие решения: нет в структуре / отличается знаками / неоднозначно
        if i.status not in (STATUS_NONE, STATUS_PUNCT, STATUS_AMBIG):
            continue
        # Данными архива КД считаются только .7z/.rar/.zip (решение №24).
        # ПУСТАЯ по таким данным папка (ни одного архива во всём поддереве) — вариантов
        # переименования нет: ей предлагаем только «Удалить». Раз она не определяется в УНФ
        # по своему месту и данных в ней нет — папка лишняя и её удаление и есть решение.
        # Непустые по данным папки — только варианты переименования/слияния (без «Удалить»).
        empty_by_data = _is_empty_by_archives(path)
        main = ""
        import re as _re
        m = _re.search(r"переименовать в «([^»]+)»", i.suggestion)
        if m:
            main = m.group(1)
        seen = set()
        variants = []
        for title, code in cands:
            lbl = title if not code else f"{title} ({code})"
            if lbl not in seen:
                seen.add(lbl)
                variants.append(lbl)
        if empty_by_data:
            variants = ["Удалить"]
        else:
            if main and main not in seen and main not in [v.split(" (")[0] for v in variants]:
                variants.insert(0, f"{main}")
        certainty = ""
        if len(i.codes) == 1:
            certainty = "высокая" if i.level == 0 else ("средняя" if i.level == 1 else "низкая")
        group_path_of = "/".join(exp.groups[i.codes[0]].parts) if len(i.codes) == 1 else ""
        proposed_code = i.codes[0] if len(i.codes) == 1 else ""
        # перечень вариантов удобным для человека текстом (имя + код) или «Удалить»
        variants_text = " | ".join(variants) if variants else ""
        proposal_rows.append([path, group_path_of, proposed_code, certainty,
                              i.suggestion, variants_text, ""])   # последняя — колонка «Выбор»
    proposal_rows.sort(key=lambda r: (r[3], r[0].casefold()))

    # Варианты «Выбор» для колонки подтверждения на листе «Файлы». Определяются по виду
    # и рекомендации, чтобы пользователь выбрал действие из подготовленных (или ввёл своё).
    def _file_choice_variants(fd) -> list:
        kind = fd.kind
        v = []
        if kind == "файл не на своём месте" and fd.expected_folder:
            v.append(f"перенести в «{fd.expected_folder}»")
        if (kind == "код не в начале имени файла"
                or kind == "название в имени файла отличается от УНФ"
                or "переименовать по артикулу, найденному внутри архива" in kind
                or ("формат" in kind and fd.codes and fd.suggestion)):
            if fd.suggestion:
                v.append(f"переименовать в «{fd.suggestion}»")
        if "вне области работы" in kind:
            v.append("в исключённую")
        if not v and fd.suggestion:
            v.append(fd.suggestion)
        return v

    file_rows = []
    for fd in findings:
        variants = _file_choice_variants(fd)
        choice = ""           # колонка «Выбор» — заполняет пользователь
        file_rows.append([fd.severity, fd.kind, fd.file.name, fd.file.folder or ROOT_LABEL, fd.folder_status,
                          ", ".join(fd.codes), fd.expected_folder, fd.detail, fd.suggestion,
                          " | ".join(variants), choice,
                          round(fd.file.size / 1024), fmt_time(fd.file.mtime)])
    file_rows.sort(key=lambda r: (SEVERITY_ORDER[r[0]], r[1], r[3].casefold(), r[2].casefold()))

    kinds = Counter((fd.severity, fd.kind) for fd in findings)

    lines = [
        ("h", "Источник", ""),
        ("r", "Структура УНФ", str(args.unf)),
        ("r", "Выгрузка изменена", fmt_time(args.unf.stat().st_mtime)),
        ("r", "Архив на диске", str(args.root)),
        ("r", "Отчёт создан", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("r", "Режим", "только папки" if args.folders_only else "папки и файлы"),
        ("h", "Структура и диск", ""),
        ("r", f"Групп в «{ROOT_GROUP_NAME}», для которых нужны папки", len(exp.groups)),
        ("r", "Папок на диске", len(scan.folders)),
        ("r", "Файлов на диске", len(scan.files)),
        ("r", "Исключено папок (EXCLUDE_DIRS)", len(scan.excluded)),
        ("r", "Папок, которые не удалось прочитать", len(scan.errors)),
        ("h", "Папки на диске по статусам", ""),
    ]
    for status in (STATUS_OK, STATUS_CASE, STATUS_CHARS, STATUS_PUNCT, STATUS_NONE, STATUS_AMBIG, STATUS_INSIDE):
        lines.append(("r", status, folder_stats[status]))
    lines += [
        ("r", "Групп УНФ, у которых на диске несколько папок", len(collisions)),
        ("r", "Групп с действующими изделиями, у которых папки на диске ещё нет", len(missing)),
        ("r", "Папок с предложением соответствия (лист «Предложения по папкам»)", len(proposal_rows)),
    ]
    if not args.folders_only:
        lines.append(("h", "Файлы", ""))
        for key in ("файлов", "на своём месте", "не на своём месте", "без кода", "несколько кодов",
                    "код не найден в УНФ", "код группы", "вне области: недействительно",
                    "вне области: не «Товары»", "имя не по формату", "не архив", "полный путь слишком длинный"):
            lines.append(("r", key, file_stats[key]))
        lines.append(("r", "Кодов, встречающихся в нескольких файлах", len({r[1] for r in dup_rows})))
    lines += [
        ("h", "Как читать отчёт", ""),
        ("r", "Папки", "все папки диска со статусом; красным отмечено то, чего нет в структуре"),
        ("r", "Нет на диске", "группы с действующими изделиями без папки на диске (нормально, пока для них нет файлов)"),
        ("r", "Файлы", "что не так с файлами; «вне области работы» и «формат имени» — справочные"),
        ("r", "Дубли по коду", "один код в нескольких файлах"),
        ("r", "По веткам", "обзор по верхним папкам архива"),
        ("r", "Предложения по папкам", "папки, которым программа предлагает группу УНФ; подтвердите колонку «Код группы»"),
        ("r", "Важно", "отчёт ничего не меняет; исправления будут на следующих этапах"),
    ]

    wb = openpyxl.Workbook()
    write_summary(wb, lines)
    write_table(wb, "Папки",
                ["Серьёзность", "Путь на диске", "Уровень", "Статус", "Группа в структуре", "Код группы",
                 "Файлов прямо", "Файлов всего", "Подробности", "Рекомендация"],
                folder_rows, [13.29, 47.14, 12.14, 20.14, 27.71, 15.14, 10.43, 8.71, 64.0, 27.71], severity_col=0)
    write_table(wb, "Нет на диске", ["Группа в структуре", "Изделий прямо", "Изделий всего", "Код группы"],
                missing_rows, [90, 12, 12, 14])
    ws_prop = write_table(wb, "Предложения по папкам",
                ["Путь на диске", "Предлагаемая группа", "Код группы", "Уверенность", "Основание",
                 "Варианты (имя + код)", "Выбор"],
                proposal_rows, [55.57, 33.43, 11.0, 16.43, 38.29, 72.0, 11.0])
    # выпадашка в колонке «Выбор» (G): варианты из колонки «Варианты (имя + код)» той же строки,
    # разделённые « | ». Пустая ячейка = пропуск, свободный ввод разрешён (errorStyle=warning).
    from openpyxl.worksheet.datavalidation import DataValidation
    for rr in range(2, 2 + len(proposal_rows)):
        cell_variants = ws_prop.cell(row=rr, column=6).value or ""
        options = [v.strip() for v in str(cell_variants).split("|") if v.strip()]
        if not options:
            continue
        # добавить свободный ввод через отдельное значение-подсказку нельзя; поэтому
        # разрешаем пустое и любой текст при помощи errorStyle=warning
        d = DataValidation(type="list", formula1='"' + ",".join(options) + '"',
                           allow_blank=True, showErrorMessage=False, showInputMessage=True)
        d.errorStyle = "warning"
        ws_prop.add_data_validation(d)
        d.add(ws_prop.cell(row=rr, column=7))
    if not args.folders_only:
        ws_files = write_table(wb, "Файлы",
                    ["Серьёзность", "Вид", "Файл", "Папка на диске", "Статус папки", "Код", "Ожидаемая папка",
                     "Подробности", "Рекомендация", "Варианты (действия)", "Выбор", "Размер КБ", "Изменён"],
                    file_rows, [9.71, 21.86, 54.57, 23.29, 14.43, 14.86, 23.29, 33.57, 26.29, 34.0, 11.0,
                                8.57, 17.0], severity_col=0)
        # выпадашка в колонке «Выбор» (K): варианты из колонки «Варианты (действия)» (J)
        # той же строки, разделённые « | ». Пустая ячейка = пропуск, свободный ввод разрешён.
        from openpyxl.worksheet.datavalidation import DataValidation
        for rr in range(2, 2 + len(file_rows)):
            cell_variants = ws_files.cell(row=rr, column=10).value or ""
            options = [v.strip() for v in str(cell_variants).split("|") if v.strip()]
            if not options:
                continue
            d = DataValidation(type="list", formula1='"' + ",".join(options) + '"',
                               allow_blank=True, showErrorMessage=False, showInputMessage=True)
            d.errorStyle = "warning"
            ws_files.add_data_validation(d)
            d.add(ws_files.cell(row=rr, column=11))
        write_table(wb, "Дубли по коду",
                    ["Группа", "Код", "Где лежат", "Содержимое", "Папка на диске", "Файл", "Размер КБ", "Изменён",
                     "Ожидаемая папка"], dup_rows, [8, 14, 16, 40, 60, 50, 10, 16, 60])
    write_table(wb, "По веткам",
                ["Верхняя папка", "Статус", "Подпапок", "Не из структуры", "С отличиями в имени", "Дубли папок",
                 "Файлов", "Не на своём месте", "Без кода"],
                branch_rows(folder_info, findings, scan.files), [50, 40, 10, 12, 14, 10, 10, 12, 10])
    service = [["исключена (EXCLUDE_DIRS)", p, ""] for p in scan.excluded]
    service += [["ошибка чтения", p, e] for p, e in scan.errors]
    write_table(wb, "Служебное", ["Что", "Путь", "Подробности"], service, [26, 90, 70])

    args.out.mkdir(parents=True, exist_ok=True)
    out_path = args.out / f"archive_state_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    wb.save(out_path)

    log("Папки по статусам: " + "; ".join(f"{k}: {v}" for k, v in folder_stats.most_common()))
    if not args.folders_only:
        log("Файлы: " + "; ".join(f"{k}: {file_stats[k]}" for k in
                                   ("на своём месте", "не на своём месте", "без кода", "несколько кодов",
                                    "код не найден в УНФ", "не архив") if file_stats[k]))
    log(f"Отчёт: {out_path}")
    log(f"Готово за {round(time.monotonic() - start, 1)} сек.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except UnfFormatError as e:
        log(f"Ошибка: {e}")
        sys.exit(1)
    except Exception:
        log("КРИТИЧЕСКАЯ ОШИБКА:\n" + traceback.format_exc())
        sys.exit(1)
