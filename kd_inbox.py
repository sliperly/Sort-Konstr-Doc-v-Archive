"""
Режим «Номенклатурщик»: автоматическая раскладка вновь поступающих архивов КД.

Каталог входящих («Номенклатурщик») — это каталог-источник, куда конструкторы
кладут новые архивы чертежей. По сути любой архив там «не на своём месте»: его
нужно перенести в папку действующего электронного архива, повторяющую структуру
УНФ.

Принцип работы (соответствует ТЗ и решениям):
- код изделия определяется из имени файла (НФ-XXXXXXXX) либо — при отсутствии
  кода в имени — по точному совпадению артикула внутри архива с УНФ;
- определили код -> файл переносится в целевую папку (OP_MOVE). Применяется тем
  же правилом, что и обычный перенос «не на своём месте» (замена по дате);
- определить код надёжно не удалось -> файл остаётся во входящих и попадает в
  отчёт для ручного решения (с кандидатами, если они есть).

Модуль формирует план операций (список кортежей как в этапе 3) и список
нераспознанных; применение выполняет штатный apply_plan (kd_stage3).

Только чтение диска: сам ничего не переносит, только строит план.
"""

from dataclasses import dataclass
from pathlib import Path

from kd_disk import DiskFile, scan_archive
from kd_match import find_codes, detect_code_inside_archive


# Признак, что файл является архивом КД (по расширению). Входящий каталог
# должен содержать только архивы; прочее показываем в отчёте как «не архив».
ARCHIVE_EXTS = {".rar", ".zip", ".7z", ".RAR", ".ZIP", ".7Z"}


@dataclass
class InboxFinding:
    """Нераспознанный файл из входящих (остаётся на месте)."""
    name: str
    reason: str                       # причина, почему не определён код
    candidates: list = None           # [(имя, код, уверенность), ...] или None


def build_inbox_plan(inbox: Path, archive_root: Path, tree, texts=None):
    """Строит план раскладки архивов из входящих.

    Возвращает (plan_items, unresolved), где:
      plan_items  — список кортежей операции OP_MOVE (как в этапе 3);
      unresolved  — список InboxFinding (нераспознанные, остаются во входящих);
      text_ops    — (только для диагностики) не используется.
    """
    from kd_stage3 import OP_MOVE

    scan = scan_archive(inbox)
    plan_items = []
    unresolved = []

    # дерево пути: code -> parts берём из build_scope через этап 1
    from kd_stage1 import build_scope
    root_codes, scope = build_scope(tree)
    # scope[code] = (node, parts). parts — сегменты папки относительно корня архива.
    def target_parts(code: str):
        entry = scope.get(code)
        return entry[1] if entry else None

    for f in scan.files:
        if not f.is_archive:
            unresolved.append(InboxFinding(f.name, "не архивное расширение", None))
            continue

        code = ""
        # 1) код НФ в имени файла
        codes = [c for c, _written in find_codes(f.name)]
        if len(codes) == 1:
            code = codes[0]
        elif len(codes) > 1:
            unresolved.append(InboxFinding(f.name, "несколько кодов НФ в имени", None))
            continue

        # 2) нет кода в имени — ищем по артикулу внутри архива (точное совпадение)
        if not code:
            inner = detect_code_inside_archive(f, inbox, tree)
            if inner:
                code = inner
            else:
                unresolved.append(InboxFinding(f.name,
                    "код НФ отсутствует, артикул не совпал с УНФ", None))
                continue

        # 3) определён код — строим целевую папку и перенос
        parts = target_parts(code)
        if parts is None:
            unresolved.append(InboxFinding(f.name, f"код {code} не найден в УНФ",
                                           [(None, code, None)]))
            continue
        src = Path(inbox) / f.folder / f.name if f.folder else Path(inbox) / f.name
        dst = Path(archive_root) / "/".join(parts) / f.name
        # Защита: если перенос в целевую папку сделает путь недоступным (>259) —
        # не переносим, файл остаётся во входящих на ручное решение (ТЗ 4.4).
        from kd_stage3 import _path_too_long
        if _path_too_long(dst, Path(archive_root)):
            unresolved.append(InboxFinding(
                f.name, "целевая папка слишком глубокая — путь после переноса превысит предел",
                [(None, code, None)]))
            continue
        plan_items.append((OP_MOVE, str(src), str(dst), code, f.size, None))

    return plan_items, unresolved


def render_inbox_report(unresolved, texts=None) -> str:
    """Текстовая сводка нераспознанных (для консоли / отчёта)."""
    if not unresolved:
        return "Все архивы из «Номенклатурщика» распознаны и занесены в план переноса."
    lines = ["Нераспознанные файлы (остаются во входящих, нужна ручная проверка):"]
    for u in unresolved:
        lines.append(f"- {u.name}: {u.reason}")
    return "\n".join(lines)