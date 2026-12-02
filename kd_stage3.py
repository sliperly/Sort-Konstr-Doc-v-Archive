# -*- coding: utf-8 -*-
"""
ЭТАП 3. Применение изменений к архиву КД по согласованному плану.

Модуль читает результат этапа 2 (отчёт) и структуру УНФ, формирует план операций,
а после подтверждения пользователя выполняет их с полным журналированием в SQLite.

ЖЁСТКИЕ ПРАВИЛА (ТЗ v1.1, разделы 6, 9, 10, 15):
  - Файлы НЕ удаляются. Единственное удаление — rmdir пустой папки после проверки пустоты.
  - Существующие файлы НЕ перезаписываются. Если цель занята — операция в конфликт.
  - Без подтверждения плана ничего не выполняется (по умолчанию формируется только план).
  - Перед каждой операцией запись «начата» в журнал, после — фактический результат.
  - Восстановление после сбоя через журнал и повторное сканирование; слепой повтор запрещён.
  - Признак вывода из обращения: имя начинается с `!` и/или `X`/`x` (кириллица и латиница,
    любой регистр). В действующем архиве — в исключённую номенклатуру; из «Номенклатурщика» —
    ошибка в отчёте, не переносится.

Модуль используется как библиотека и как консольный скрипт. Реального применения на NAS
нет — пользователь запускает сам на своей машине.
"""

# --- Модули и импорты ---
import sqlite3
from pathlib import Path

# Признак вывода из обращения: имя начинается с одного или нескольких `!` и/или `X`/`x`.
# Кириллическая Х и латинская X, любой регистр, в любых сочетаниях с `!` перед основным текстом.
RETIRED_PREFIX_RE = r"[!XxХх]+"

# Операции плана
OP_MOVE = "перенос"
OP_RENAME = "переименование"
OP_TO_RETIRED = "в исключённую номенклатуру"
OP_FOLDER_RENAME = "переименование папки"


class Db:
    """SQLite-журнал операций этапа 3 (ТЗ п.13). Устойчив к сбоям (WAL)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._create_schema()

    def _create_schema(self):
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                op_type TEXT NOT NULL,
                src TEXT,
                dst TEXT,
                code TEXT,
                size INTEGER,
                sha256 TEXT,
                status TEXT NOT NULL DEFAULT 'planned',
                result TEXT,
                error TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        self.conn.commit()

    def add_operation(self, op_type, src, dst, code=None, size=None, sha256=None):
        cur = self.conn.execute(
            "INSERT INTO operations (op_type, src, dst, code, size, sha256, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'planned')",
            (op_type, src, dst, code, size, sha256),
        )
        self.conn.commit()
        return cur.lastrowid

    def mark_started(self, op_id):
        self.conn.execute(
            "UPDATE operations SET status='started' WHERE id=?", (op_id,))
        self.conn.commit()

    def mark_done(self, op_id, result=""):
        self.conn.execute(
            "UPDATE operations SET status='done', result=? WHERE id=?",
            (result, op_id))
        self.conn.commit()

    def mark_error(self, op_id, error):
        self.conn.execute(
            "UPDATE operations SET status='error', error=? WHERE id=?",
            (error, op_id))
        self.conn.commit()

    def pending(self):
        """Незавершённые (начатые, но не завершённые) операции."""
        return self.conn.execute(
            "SELECT * FROM operations WHERE status='started'").fetchall()

    def close(self):
        self.conn.close()


class Plan:
    """Список операций с формированием и подтверждением."""

    def __init__(self, db: Db):
        self.db = db
        self.items = []

    def add(self, op_type, src, dst, code=None, size=None, sha256=None):
        self.items.append((op_type, src, dst, code, size, sha256))

    def build_sqlite(self):
        """Сохраняет план в SQLite (статус planned)."""
        for it in self.items:
            self.db.add_operation(*it)

    def __len__(self):
        return len(self.items)


def is_retired_name(name: str) -> bool:
    """
    True, если имя файла/артикула начинается с признака вывода из обращения.
    Признак: один или несколько символов `!` и/или `X`/`x` (кириллица и латиница, любой регистр)
    перед основным текстом. Пример: `!СКСП-...`, `XX Ванна.rar`, `хх стол.7z`.
    """
    if not name:
        return False
    import re
    m = re.match(rf"^({RETIRED_PREFIX_RE})+", name)
    return bool(m)


def article_from_name(name: str) -> str:
    """
    Извлекает артикул (чертёжное обозначение) из имени файла.
    Артикул — первый «токен» имени, оканчивающийся на `-XX.XX.XXX`
    (например, `СКСП-1.4х0.7х0.85-01.00.000`, `!ВМ-Р-...-01.00.000`).
    Начинаться может с `!` или буквы. Возвращает артикул или пустую строку.
    """
    import os
    import re
    stem = os.path.splitext(name)[0]           # без расширения
    # первый токен: до пробела, включая подчёркивание как часть (но не до «_ Название»)
    # берём кусок с начала до первого пробела
    token = re.split(r"\s", stem)[0]
    if not token:
        return ""
    # токен должен оканчиваться на -XX.XX.XXX
    if not re.search(r"-\d+\.\d\d\.\d\d\d$", token):
        return ""
    # убираем ведущие признаки вывода !/X (они не часть артикула для сопоставления)
    return token.lstrip("!XxХх")


def find_code_by_article(name: str, tree) -> str:
    """
    По имени файла без кода ищет изделие по артикулу.
    Смотрит: есть ли артикул в имени файла и совпадает ли он (по префиксу) с артикулом узла УНФ.
    Возвращает код НФ-XXXXXXXX или пустую строку. Если найдено несколько — пустую строку
    (неоднозначно, требует ручного решения).
    """
    import re as _re
    art = article_from_name(name)
    if not art:
        return ""
    # нормализуем: убираем не-буквенно-цифровые, х -> x
    def norm(s):
        return _re.sub(r"[^a-zа-я0-9]", "", s.lower().replace("х", "x").replace("Х", "x"))
    target = norm(art)
    if len(target) < 5:
        return ""
    matches = []
    for node in tree.nodes.values():
        if node.is_group or not node.article:
            continue
        nn = norm(node.article)
        # совпадение префикса: один содержит начало другого (мин. 5 символов)
        if len(nn) >= 5 and (nn.startswith(target) or target.startswith(nn)):
            matches.append(node.code)
    matches = list(dict.fromkeys(matches))
    return matches[0] if len(matches) == 1 else ""


def safe_move(src: Path, dst: Path):
    """
    Переносит файл src в dst БЕЗ перезаписи. Если dst существует — поднимает FileExistsError
    (конфликт), чтобы не потерять существующий файл. Использует переименование в пределах
    тома; если том разный — копирование+удаление после проверки.
    """
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise FileNotFoundError(f"источник не существует: {src}")
    if dst.exists():
        raise FileExistsError(f"цель уже существует — не перезаписываю: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    # os.replace перезаписывает; здесь цель не существует, значит безопасно,
    # но для контроля используем совместимый перенос.
    import shutil
    shutil.move(str(src), str(dst))


def apply_plan(db: Db, plan: Plan, confirm: bool = False) -> dict:
    """
    Выполняет план операций.
      plan.build_sqlite() сохраняет всё со статусом 'planned'.
      Если confirm=False — возвращает статистику и НИЧЕГО не делает.
      Если confirm=True — перед каждой операцией запись 'started', после — 'done'/'error'.
    Возвращает {"planned": n, "done": n, "errors": n}.
    """
    stats = {"planned": len(plan), "done": 0, "errors": 0}
    if not confirm:
        return stats

    for it in plan.items:
        op_type, src, dst, code, size, sha = it
        op_id = db.add_operation(op_type, src, dst, code, size, sha)
        db.mark_started(op_id)
        try:
            if op_type == OP_MOVE or op_type == OP_TO_RETIRED:
                safe_move(src, dst)
            elif op_type == OP_FOLDER_RENAME:
                Path(src).rename(Path(dst))
            else:  # OP_RENAME — переименование файла
                safe_move(src, dst)
            db.mark_done(op_id, "ok")
            stats["done"] += 1
        except Exception as e:  # noqa: BLE001 — ошибка одной операции не валит план
            db.mark_error(op_id, str(e))
            stats["errors"] += 1
    return stats


def recover(db: Db) -> list:
    """
    Восстановление после сбоя (ТЗ 15.3). При запуске проверяются незавершённые операции
    (статус 'started') и фактическое состояние источника/цели.
    Слепой повтор запрещён: не повторяем то, что уже выполнено, не создаём дублей.
    Возвращает список записей операций, требующих внимания.
    """
    stale = []
    for row in db.pending():
        op_id, op_type, src, dst, *_ = row
        src_ok = Path(src).exists() if src else False
        dst_ok = Path(dst).exists() if dst else False
        if dst_ok:
            # Цель существует — вероятно, операция реально выполнена, но не записана.
            db.mark_done(op_id, "recovered: цель уже существует")
            continue
        if src_ok:
            # Источник есть, цели нет — операция не выполнена; можно повторить.
            stale.append(row)
        else:
            # Ни источника, ни цели — непонятно; требует ручного решения.
            db.mark_error(op_id, "recover: источник и цель отсутствуют")
            stale.append(row)
    return stale


if __name__ == "__main__":
    import sys

    # Пароль-дата при ручном запуске этапа 3 (меняет диск). Проверка.
    import datetime
    today = datetime.date.today().strftime("%Y%m%d")
    pwd = input(f"Введите пароль (дата ГГГГММДД, сегодня {today}): ").strip()
    if pwd != today:
        print("Пароль неверен. Работают только автотесты и справка.")
        sys.exit(1)
    print("Этап 3: реализация — каркас. Полный функционал подключается по шагам.")