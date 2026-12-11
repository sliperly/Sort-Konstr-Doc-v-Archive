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
from kd_match import (find_codes, detect_code_inside_archive,
                      article_from_basename, find_code_by_article_in_tree)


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

        # Подпапка «Ошибки» во входящих — корзина для неразобранного: сюда конструкторы
        # будут складывать всё, что не удалось обработать автоматически. Такую папку не
        # раскладываем и не переносим — файлы остаются в ней на ручную разборку.
        if f.folder and f.folder.split("/")[0] == "Ошибки":
            unresolved.append(InboxFinding(f.name, "папка «Ошибки» — на ручную разборку", None))
            continue

        code = ""
        # 1) код НФ в имени файла
        codes = [c for c, _written in find_codes(f.name)]
        if len(codes) == 1:
            code = codes[0]
        elif len(codes) > 1:
            # Несколько кодов НФ в имени — однозначно разложить нельзя. Такой архив
            # отправляется в корзину «Ошибки» входящих (на ручную разборку конструкторов).
            dst = Path(inbox) / "Ошибки" / f.name
            plan_items.append((OP_MOVE, str(Path(inbox) / f.name), str(dst),
                               "|".join(codes), f.size, None))
            continue

        # 2) нет кода в имени — ищем по артикулу в имени файла (точное совпадение с УНФ)
        if not code:
            art = article_from_basename(f.name)
            if art:
                by_art = find_code_by_article_in_tree(art, tree)
                if by_art:
                    code = by_art

        # 3) нет кода и артикула в имени — ищем артикул внутри архива (точное совпадение)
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
        folder_path = "/".join(parts) if parts else ""
        dst = Path(archive_root) / folder_path / f.name if folder_path else Path(archive_root) / f.name
        # Защита: если перенос в целевую папку сделает путь недоступным (>259) —
        # сокращаем имя файла (сохраняя НФ-код, начало имени и расширение), ТЗ 4.4.
        from kd_stage3 import _path_too_long, _shorten_name
        if _path_too_long(dst, Path(archive_root)):
            short_name = _shorten_name(f.name, Path(archive_root),
                                       folder_path.replace("/", "\\"))
            short_dst = Path(archive_root) / folder_path / short_name if folder_path \
                else Path(archive_root) / short_name
            if _path_too_long(short_dst, Path(archive_root)):
                unresolved.append(InboxFinding(
                    f.name, "целевая папка слишком глубокая — путь после переноса превысит предел",
                    [(None, code, None)]))
                continue
            # переименовываем при переносе: источник -> цель с сокращённым именем
            plan_items.append((OP_MOVE, str(src), str(short_dst), code, f.size, None))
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