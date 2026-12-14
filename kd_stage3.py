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

from kd_common import INBOX_ROOT, UNF_REPORT

# Признак вывода из обращения: имя начинается с одного или нескольких `!` и/или `X`/`x`.
# Кириллическая Х и латинская X, любой регистр, в любых сочетаниях с `!` перед основным текстом.
RETIRED_PREFIX_RE = r"[!XxХх]+"

# Сегмент папки, который НЕ является целевой папкой УНФ. Перенос в неё не формируется.
DUP_FOLDER_SEGMENT = "дубли"

# Метка корня архива в отчёте этапа 2 (лист «Папка на диске» для файлов в корне).
# Это НЕ реальная подпапка — при построении пути файла её нужно считать пустой.
ROOT_LABEL = "(корень архива)"

# Операции плана
OP_MOVE = "перенос"
OP_RENAME = "переименование"
OP_TO_RETIRED = "в исключённую номенклатуру"
OP_FOLDER_RENAME = "переименование папки"
OP_MERGE_FOLDER = "слияние папки"
OP_DELETE_FOLDER = "удаление папки"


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
        self.skipped = []   # строки отчёта, которые НЕ удалось сопоставить (для вывода в --plan)

    def add(self, op_type, src, dst, code=None, size=None, sha256=None):
        self.items.append((op_type, src, dst, code, size, sha256))

    def skip(self, reason, path=""):
        """Отмечает строку отчёта, которую пришлось пропустить (с причиной)."""
        self.skipped.append((reason, path))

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


def retired_target(retired_root: Path, folder: str, filename: str, code: str = "") -> Path:
    """
    Целевой путь файла в «Исключённой номенклатуре».
    Сохраняет относительный путь folder (ТЗ 6.6/10). Имя строится как:
      НФ-код ГГГГ-ММ-ДД_ЧЧ-ММ-СС.расш  (+ `_NNN` перед расширением при коллизии).
    Если код неизвестен — берётся исходное имя без кода, но с датой.
    """
    import datetime
    import os
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    ext = os.path.splitext(filename)[1]
    if code:
        base_name = f"{code} {stamp}"
    else:
        # без кода: исходное имя до расширения + дата
        stem = os.path.splitext(filename)[0]
        base_name = f"{stem} {stamp}"
    target = retired_root / folder if folder else retired_root
    candidate = target / f"{base_name}{ext}"
    n = 1
    while candidate.exists():
        candidate = target / f"{base_name}_{n:03d}{ext}"
        n += 1
    return candidate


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


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def apply_plan(db: Db, plan: Plan, confirm: bool = False, retired_root: Path = None) -> dict:
    """
    Выполняет план операций.
      plan.build_sqlite() сохраняет всё со статусом 'planned'.
      Если confirm=False — возвращает статистику и НИЧЕГО не делает.
      Если confirm=True — перед каждой операцией запись 'started', после — 'done'/'error'.
    Правило при переносе в папку, где уже есть файл (по коду/имени) — сравнение по дате модификации:
      - переносимый НОВЕЕ цели: старый в «Исключённую», переносимый на место;
      - переносимый СТАРШЕ или равен цели: переносимый в «Исключённую» (цель остаётся);
      - равные даты: в error/conflict (не переносим, решает пользователь).
    retired_root — корень «Исключённой номенклатуры» (нужен для переноса старых версий).
    Возвращает {"planned": n, "done": n, "errors": n, "conflicts": n, "to_retired": n}.
    """
    stats = {"planned": len(plan), "done": 0, "errors": 0, "conflicts": 0, "to_retired": 0}

    # Порядок применения: сначала переносы, потом исключения, потом переименования папок,
    # чтобы переносимый файл не натыкался на ещё не убранный дубль.
    # Порядок применения: сначала вывод в Исключённую и переносы (дубли/не на месте),
    # потом переименования и работа с папками. Так уходящий в Исключённую файл
    # (или переносимый «не на своём месте») не мешает последующему переименованию
    # одноимённого сохраняемого файла в «Готовой».
    order = {OP_TO_RETIRED: 0, OP_MOVE: 0, OP_RENAME: 1, OP_FOLDER_RENAME: 2, OP_MERGE_FOLDER: 2, OP_DELETE_FOLDER: 2}

    # Внутри одного типа операции переносим несколько вариантов одного и того же изделия
    # (одинаковый код) в хронологическом порядке: сначала самый старый файл, потом новее.
    # Это защищает от того, что старую версию перенесём после новой и она накроет её при
    # совпадении имён/переносе по дате. Для разных кодов порядок неважен.
    def _apply_key(it):
        op_type, src, dst, code, size, sha = it
        try:
            mt = _file_mtime(Path(src))
        except Exception:
            mt = float("inf")
        return (order.get(op_type, 3), code or "", mt, str(src))
    items = sorted(plan.items, key=_apply_key)

    if not confirm:
        return stats

    # Реестр выполненных переносов: имя файла -> актуальный путь. Нужен для OP_TO_RETIRED,
    # когда дубль уже перенесён в этот же прогон и исключать надо по новому пути.
    moved_files = {}

    for it in items:
        op_type, src, dst, code, size, sha = it
        op_id = db.add_operation(op_type, src, dst, code, size, sha)
        db.mark_started(op_id)
        try:
            # --- Перенос с возможной заменой по дате ---
            if op_type == OP_MOVE:
                dst_p = Path(dst)
                if dst_p.exists():
                    src_mt, dst_mt = _file_mtime(Path(src)), _file_mtime(dst_p)
                    if abs(src_mt - dst_mt) < 1:
                        # равные даты (секунды) — не решаем: конфликт
                        db.mark_error(op_id, "конфликт: равная дата, перенос невозможен без решения")
                        stats["conflicts"] += 1
                        stats["errors"] += 1
                        continue
                    if src_mt > dst_mt:
                        # переносимый новее: старый в исключённую, затем на место
                        if retired_root:
                            old_dst = retired_target(retired_root, dst_p.parent.name, dst_p.name, code)
                            safe_move(dst_p, old_dst)
                            stats["to_retired"] += 1
                        safe_move(Path(src), dst_p)
                        moved_files[Path(src).name] = str(dst_p)
                        db.mark_done(op_id, "ok (замена: старая версия в исключённую)")
                        stats["done"] += 1
                    else:
                        # переносимый старше: его в исключённую, цель оставить
                        if retired_root:
                            redir = retired_target(retired_root, Path(src).parent.name, Path(src).name, code)
                            safe_move(Path(src), redir)
                            stats["to_retired"] += 1
                        db.mark_done(op_id, "переносимый старше: отправлен в исключённую")
                        stats["done"] += 1
                    continue
                # цели нет — обычный перенос
                safe_move(Path(src), dst_p)
                moved_files[Path(src).name] = str(dst_p)
                db.mark_done(op_id, "ok")
                stats["done"] += 1
            elif op_type == OP_TO_RETIRED:
                src_p = Path(src)
                # если источник уже сдвинут переносом в этом прогоне — ищем актуальный путь
                if not src_p.exists() and src_p.name in moved_files:
                    src_p = Path(moved_files[src_p.name])
                # целевой путь пересчитываем В МОМЕНТ применения через retired_target: имя по коду+дате,
                # а при совпадении с уже существующим файлом в Исключённой добавляется _NNN.
                # Это важно, когда в один прогон в Исключённую уходит несколько файлов одного кода —
                # иначе все получали бы одинаковое имя по времени запуска (конфликт).
                dst_p = Path(dst)
                retire_folder = Path(dst_p).parent
                actual_dst = retired_target(Path(retired_root), str(retire_folder.relative_to(Path(retired_root))),
                                            src_p.name, code)
                safe_move(src_p, actual_dst)
                # файл покинул действующий архив — удаляем запись о его переносе из реестра
                moved_files.pop(src_p.name, None)
                db.mark_done(op_id, "ok")
                stats["done"] += 1
            elif op_type == OP_FOLDER_RENAME:
                # защита от коллизии/слияния: не переименовываем, если цель уже существует
                if Path(dst).exists():
                    raise FileExistsError(f"цель уже существует — не переименовываю: {dst}")
                Path(src).rename(Path(dst))
                db.mark_done(op_id, "ok")
                stats["done"] += 1
            elif op_type == OP_MERGE_FOLDER:
                # слияние папки-дубля (src) в существующую правильную папку (dst):
                # переносим содержимое src в dst без перезаписи, затем пустую src — в Исключённую.
                src_p, dst_p = Path(src), Path(dst)
                if not dst_p.is_dir():
                    raise FileNotFoundError(f"целевая папка для слияния не существует: {dst}")
                if not src_p.is_dir():
                    raise FileNotFoundError(f"папка-источник для слияния не существует: {src}")
                # переносим каждый элемент src в dst, не перезаписывая существующее
                for item in os.listdir(src_p):
                    spath = src_p / item
                    dpath = dst_p / item
                    if dpath.exists():
                        # конфликт — не трогаем существующее, потомок источника станет дублем
                        raise FileExistsError(f"при слиянии цель занята: {dpath}")
                    safe_move(spath, dpath)
                # папка-источник теперь пуста — переносим её в Исключённую
                if retired_root and src_p.is_dir():
                    retire = retired_target(retired_root, src_p.parent.name, src_p.name, code)
                    safe_move(src_p, retire)
                    stats["to_retired"] += 1
                else:
                    src_p.rmdir()  # если Исключённой нет — удаляем пустую (по ТЗ допустимо)
                db.mark_done(op_id, "ok")
                stats["done"] += 1
            elif op_type == OP_DELETE_FOLDER:
                # полное удаление ПУСТОЙ папки (безопасно: rmdir не удалит непустую)
                src_p = Path(src)
                if not src_p.exists():
                    raise FileNotFoundError(f"папка не найдена: {src}")
                if src_p.is_dir():
                    if any(src_p.iterdir()):
                        raise OSError("папка не пуста — удаление отменено")
                    src_p.rmdir()
                db.mark_done(op_id, "ok")
                stats["done"] += 1
            else:  # OP_RENAME — переименование файла
                safe_move(Path(src), Path(dst))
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


def group_path(tree, code: str) -> str:
    """Относительный путь группы в структуре УНФ по коду (последовательность названий от корня)."""
    if not tree or code not in tree.nodes:
        return ""
    parts = []
    cur = tree.nodes[code]
    while cur is not None and cur.parent:
        parts.append(cur.name.strip())
        cur = tree.nodes.get(cur.parent)
    return "/".join(reversed(parts))


def _count_codes(name: str) -> int:
    """Сколько различных кодов НФ-XXXXXXXX в имени файла."""
    import re
    return len(set(re.findall(r"НФ-\d{8}", name)))


# ═════════════════════════════════════════════════════════════════════════════
#  МЕХАНИЗМ СОКРАЩЕНИЯ ИМЕНИ / ОЦЕНКИ ДЛИНЫ ПУТИ — ОТКЛЮЧЁН И ЗАКОММЕНТИРОВАН
#
#  ВНИМАНИЕ: этот механизм НЕ работает и НЕ должен использоваться.
#  Ниже закомментирован весь код, а не «рабочая заглушка». Не раскомментируйте
#  его по ошибке, приняв за функционал.
#
#  Раньше сокращение имени служило обходным манёвром, чтобы ужать полный путь
#  файла под классический предел Windows (MAX_FILE_PATH=259). Выяснилось, что
#  длина пути НЕ является существенным ограничителем для построения структуры
#  папок по структуре 1С УНФ (на рабочих машинах включён режим длинных путей,
#  LongPathsEnabled=1), поэтому весь механизм оценки длины пути и сокращения
#  имён больше не актуален.
#
#  Следствия для остального кода:
#    - kd_match.classify_files больше не выдаёт статус «полный путь слишком длинный»;
#    - kd_inbox.build_inbox_plan переносит архивы без сокращения имени;
#    - в build_plan_from_report строки вида «полный путь слишком длинный» уходят
#      в skip («на ручное решение») без сокращения.
#
#  Полную историческую реализацию можно восстановить из истории git.
# ═════════════════════════════════════════════════════════════════════════════
#   def _shorten_name(name: str, root: Path, folder: str, limit: int = MAX_FILE_PATH) -> str:
#       """Историческая реализация (отключена): отрезала хвост имени, чтобы полный
#       путь не превышал limit. Больше не применяется."""
#       ...
#
#   def _full_path_len(root: Path, folder: str, name: str) -> int:
#       """Длина полного пути root + folder + name (формула из kd_match)."""
#       ...
#
#   def _path_too_long(dst: Path, archive_root: Path) -> bool:
#       """Историческая реализация (отключена): True, если полный путь до файла dst
#       превысит предел MAX_FILE_PATH. Больше не применяется."""
#       ...


def _split_ext_of_tail(name: str):
    """Отделяет расширение от имени, считая расширением фрагмент после последней
    точки только в том случае, если после неё нет пробела (т.е. настоящий конец
    имени). Точки внутри названия/артикула (напр. «С430-0.8-БД» или «01.00.000»)
    расширением не считаются."""
    dot = name.rfind(".")
    if dot == -1:
        return name, ""
    tail = name[dot + 1:]
    if " " in tail:
        return name, ""
    return name[:dot], name[dot:]


def _is_dup_folder(expect: str) -> bool:
    """True, если ожидаемая папка содержит сегмент «дубли» (не целевая папка УНФ)."""
    return any(seg.lower() == DUP_FOLDER_SEGMENT for seg in expect.split("/")) or \
           expect.lower().endswith(DUP_FOLDER_SEGMENT)


def _apply_file_choice(plan, choice: str, src: Path, folder: str, code: str,
                       expect: str, retired_root: Path, tree, node_name, archive_root: Path) -> bool:
    """Применяет подтверждение пользователя из колонки «Выбор» листа «Файлы».

    Возвращает True, если выбор распознан и операция(и) добавлены в план; иначе False —
    выбор не понятен, пусть отработает обычная авто-логика.

    Поддерживаемые значения choice:
      - «перенести в «<папка>»»      -> OP_MOVE в указанную папку;
      - «переименовать в «<имя>»»    -> OP_RENAME на указанное имя в той же папке;
      - «в исключённую»              -> OP_TO_RETIRED (структура папок + дата, ТЗ 6.6/10);
      - иначе (свободный ввод)       -> трактуем как новое имя файла -> OP_RENAME.
    """
    import re as _re
    choice = choice.strip()
    if not choice:
        return False

    # «перенести в «...»»
    m = _re.match(r'^\s*перенести\s+в\s+«([^»]+)»\s*$', choice)
    if m:
        dst_folder = m.group(1).strip()
        if dst_folder == ROOT_LABEL:
            dst_folder = ""
        dst = archive_root / dst_folder / src.name if dst_folder else archive_root / src.name
        if dst != src:
            plan.add(OP_MOVE, str(src), str(dst), code=code)
        return True

    # «переименовать в «...»» — указано имя файла
    m = _re.match(r'^\s*переименовать\s+в\s+«([^»]+)»\s*$', choice)
    if m:
        new_name = m.group(1).strip()
        dst = src.parent / new_name
        if dst != src:
            plan.add(OP_RENAME, str(src), str(dst), code=code)
        return True

    # «в исключённую»
    if "исключённую" in choice.lower() or "исключенную" in choice.lower():
        dst = retired_target(retired_root, folder, src.name, code)
        plan.add(OP_TO_RETIRED, str(src), str(dst), code=code)
        return True

    # В "Выбор" введён код НФ (напр. «НФ-00014553» или «НФ-00014553 (Ванна котломоечная)»):
    # применяем к файлу БЕЗ кода — определяем имя и папку по УНФ, переименовываем и переносим.
    if not code:
        m = _re.search(r'(НФ-\d{8})', choice)
        if m:
            sel_code = m.group(1)
            sel = None
            if tree is not None and sel_code in getattr(tree, 'nodes', {}):
                node = tree.nodes[sel_code]
                if hasattr(node, 'is_group') and not node.is_group:
                    sel = node
            if sel is None:
                plan.skip(f"код {sel_code} из «Выбор» не найден в УНФ (или это группа)", str(src))
                return True
            name = sel.name.strip()
            rel = group_path(tree, sel_code)
            new_name = f"{sel_code} {name}"
            # оставляем расширение исходного файла
            import os as _os
            ext = _os.path.splitext(src.name)[1]
            if not new_name.lower().endswith(ext.lower()):
                new_name += ext
            # переименование (в текущей папке) + перенос в целевую папку группы, если она отличается
            dst_rename = src.parent / new_name
            if dst_rename != src:
                plan.add(OP_RENAME, str(src), str(dst_rename), code=sel_code)
            if rel:
                dst_folder = archive_root / rel
                dst = dst_folder / new_name
                if dst != src:
                    plan.add(OP_MOVE, str(src.parent / new_name) if dst_rename != src else str(src),
                             str(dst), code=sel_code)
            return True

    # Свободный ввод: считаем, что это новое имя файла (в текущей папке).
    new_name = choice.strip()
    if new_name and new_name != src.name:
        # имя может прийти с расширением или без; сохраняем как ввели
        dst = src.parent / new_name
        if dst != src:
            plan.add(OP_RENAME, str(src), str(dst), code=code)
        return True
    return False


def build_plan_from_report(report_path, archive_root: Path, tree=None) -> Plan:
    """
    Читает отчёт этапа 2 (Excel) и формирует план операций БЕЗ применения.
    Использует листы «Файлы» (перенос/переименование/в исключённую) и
    «Дубли по коду» (дубли -> исключённая). Возвращает Plan.

    archive_root — корень действующего архива («Готовая номенклатура»).
    tree — дерево УНФ (объект Tree из kd_unf) для актуального имени/артикула по коду.
    """
    import os
    import openpyxl

    wb = openpyxl.load_workbook(report_path, read_only=True, data_only=True)
    db = Db(Path(report_path).parent / "stage3_plan.db")
    plan = Plan(db)
    retired_root = archive_root.parent / "Исключенная номенклатура"

    def node_name(code):
        """Актуальное имя изделия из УНФ по коду, или None."""
        if tree and code in tree.nodes:
            n = tree.nodes[code]
            return n.name.strip() if not n.is_group else None
        return None

    # --- Лист «Дубли по коду» читаем ПЕРВЫМ, чтобы знать, какие файлы уходят в Исключённую.
    # Файл, являющийся дублем одного изделия, НЕ должен получать операцию переименования/
    # переноса в «Готовой» — он идёт только в Исключённую и там переименовывается по шаблону.
    # Это исключает двойное действие (переименование + в Исключённую) на один файл и
    # коллизии, когда несколько файлов одного кода переименовываются в одинаковое имя.
    dup_to_retired_src = set()
    if "Дубли по коду" in wb.sheetnames:
        ws = wb["Дубли по коду"]
        rows = list(ws.iter_rows(values_only=True))
        header = rows[0]
        col = {name: i for i, name in enumerate(header)}
        def gd(row, key):
            i = col.get(key)
            return row[i] if i is not None and i < len(row) else None
        # группируем по коду; в Исключённую идут все, кроме самого свежего по дате
        groups = {}
        for row in rows[1:]:
            if not row or not row[0]:
                continue
            code = str(gd(row, "Код") or "").strip()
            fname = str(gd(row, "Файл") or "")
            folder = str(gd(row, "Папка на диске") or "")
            modified = str(gd(row, "Изменён") or "")
            groups.setdefault(code, []).append((folder, fname, modified))
        import datetime as _dt
        def _mtime(s):
            try:
                return _dt.datetime.strptime(s.strip(), "%Y-%m-%d %H:%M")
            except Exception:
                return _dt.datetime.min
        for code, items in groups.items():
            if len(items) < 2:
                continue
            items_sorted = sorted(items, key=lambda it: _mtime(it[2]), reverse=True)
            # самый свежий остаётся; остальные -> в Исключённую
            for folder, fname, _mod in items_sorted[1:]:
                if _count_codes(fname) > 1:
                    continue
                folder = "" if folder == ROOT_LABEL else folder
                src = archive_root / folder / fname if folder else archive_root / fname
                dup_to_retired_src.add(str(src))
                # в Исключённую с сохранением структуры папок + дата/время в имени (ТЗ 6.6/10)
                dst = retired_target(retired_root, folder, fname, code)
                plan.add(OP_TO_RETIRED, str(src), str(dst), code=code)

    # --- Лист «Файлы» ---
    if "Файлы" in wb.sheetnames:
        ws = wb["Файлы"]
        rows = list(ws.iter_rows(values_only=True))
        header = rows[0]
        col = {name: i for i, name in enumerate(header)}
        def g(row, key):
            i = col.get(key)
            return row[i] if i is not None and i < len(row) else None
        for row in rows[1:]:
            if not row or not row[0]:
                continue
            kind = str(g(row, "Вид") or "")
            fname = str(g(row, "Файл") or "")
            folder = str(g(row, "Папка на диске") or "")
            code = str(g(row, "Код") or "").strip()
            expect = str(g(row, "Ожидаемая папка") or "").strip()
            choice = str(g(row, "Выбор") or "").strip()
            # «(корень архива)» — это метка корня, а не подпапка: такой folder трактуем как пустой
            folder = "" if folder == ROOT_LABEL else folder
            src = archive_root / folder / fname if folder else archive_root / fname
            if src.name.startswith("_"):
                continue
            # Файл — дубль (уходит в Исключённую по листу «Дубли по коду»). Здесь его НЕ
            # переименовываем и НЕ переносим: он получит только операцию в Исключённую
            # (из блока «Дубли по коду» ниже) и там переименуется по шаблону исключённого.
            if str(src) in dup_to_retired_src:
                continue
            # ПОДТВЕРЖДЕНИЕ ПОЛЬЗОВАТЕЛЯ в колонке «Выбор» имеет приоритет над авто-логикой.
            # Значение — одно из подготовленных этапом 2 или свободный ввод имени файла.
            if choice:
                ok = _apply_file_choice(plan, choice, src, folder, code, expect, retired_root,
                                        tree, node_name, archive_root)
                if ok:
                    continue
            # признак вывода в исключённую (с сохранением структуры папок и датой, ТЗ 6.6/10);
            # файлы с несколькими кодами не трогаем (неоднозначность -> на ручное решение)
            if is_retired_name(fname) and _count_codes(fname) <= 1:
                dst = retired_target(retired_root, folder, fname, code)
                plan.add(OP_TO_RETIRED, str(src), str(dst), code=code)
                continue
            # перенос «не на своём месте» (не в «дубли» и не для нескольких кодов)
            if kind == "файл не на своём месте" and code and expect \
                    and not _is_dup_folder(expect) and _count_codes(fname) <= 1:
                dst = archive_root / expect / fname if expect != "(корень архива)" else archive_root / fname
                plan.add(OP_MOVE, str(src), str(dst), code=code)
            # «полный путь слишком длинный» — МЕХАНИЗМ ОТКЛЮЧЁН (см. _shorten_name/_path_too_long).
            # Длина пути не ограничивает создание структуры папок по УНФ; этап 2 этот статус
            # больше не выдаёт. Если он всё же появится — такие файлы идут на ручное решение,
            # без какого-либо сокращения или переименования.
            elif kind == "полный путь слишком длинный":
                plan.skipped.append((kind, str(src),
                    "механизм сокращения длины пути отключён (длина пути не ограничивает "
                    "структуру); на ручное решение"))
            # переименование на месте по УНФ (имя меняется на «код название»).
            # Охватывает: файлы с «формат» в имени, распознанный внутри архива артикул,
            # «код не в начале имени файла» (код в конце/середине) и «название в имени
            # отличается от УНФ» (устаревшее название, код есть) — всё приводим к формату.
            elif kind and code and (
                "формат" in kind
                or "переименовать по артикулу, найденному внутри архива" in kind
                or "код не в начале имени файла" in kind
                or "название в имени файла отличается от УНФ" in kind
            ):
                name = node_name(code)
                if name:
                    ext = os.path.splitext(fname)[1]
                    full_name = f"{code} {name}{ext}"
                    dst = src.parent / full_name
                    if dst != src:
                        plan.add(OP_RENAME, str(src), str(dst), code=code)

    # --- Лист «Предложения по папкам» ---
    # Переименование/перемещение папок по выбору пользователя (ТЗ 9.2).
    # Колонка «Выбор» содержит либо «Имя (НФ-код)», либо просто «Имя» (свой ввод).
    if "Предложения по папкам" in wb.sheetnames:
        import re as _re
        ws = wb["Предложения по папкам"]
        rows = list(ws.iter_rows(values_only=True))
        header = rows[0]
        col = {name: i for i, name in enumerate(header)}
        def g(row, key):
            i = col.get(key)
            return row[i] if i is not None and i < len(row) else None
        for row in rows[1:]:
            if not row or not row[0]:
                continue
            disk_path = str(g(row, "Путь на диске") or "").strip()
            choice = str(g(row, "Выбор") or "").strip()
            if not disk_path or not choice:
                continue
            src = archive_root / disk_path
            # выбор «Удалить» — полностью стереть пустую папку
            if choice.strip() == "Удалить":
                plan.add(OP_DELETE_FOLDER, str(src), "", code="")
                continue
            # код из «Имя (НФ-000…)», если есть
            m = _re.search(r"\(?(НФ-\d{8})\)?", choice)
            folder_code = m.group(1) if m else ""
            if not folder_code:
                # свой ввод без кода — найти группу УНФ по точному имени
                name_only = _re.sub(r"\s*\(НФ-\d{8}\)\s*$", "", choice).strip()
                for code, node in tree.nodes.items():
                    if node.is_group and node.name.strip() == name_only:
                        folder_code = code
                        break
            if not folder_code:
                plan.skip("код группы не определён (нет НФ-номера или такой группы)", disk_path)
                continue
            new_rel = group_path(tree, folder_code)
            if not new_rel:
                # код есть, но нет дерева УНФ (не передан --unf) ИЛИ код отсутствует в дереве.
                # Раньше это было молчаливое continue — папка тихо терялась из плана.
                plan.skip(f"нет пути в структуре УНФ для {folder_code}: укажите --unf или проверьте код", disk_path)
                continue
            dst = archive_root / new_rel
            if dst != src:
                # если целевая папка уже существует на диске — это слияние папки-дубля,
                # а не переименование (иначе упрёмся в конфликт dst.exists()).
                op = OP_MERGE_FOLDER if Path(dst).is_dir() else OP_FOLDER_RENAME
                plan.add(op, str(src), str(dst), code=folder_code)

    wb.close()
    return plan


if __name__ == "__main__":
    import sys
    import argparse

    parser = argparse.ArgumentParser(description="Этап 3: применение изменений к архиву КД")
    parser.add_argument("--plan", action="store_true",
                        help="прочитать отчёт этапа 2 и сформировать план (без применения)")
    parser.add_argument("--report", type=Path, help="путь к отчёту этапа 2 (archive_state_*.xlsx)")
    parser.add_argument("--root", type=Path, help="корень действующего архива")
    parser.add_argument("--unf", type=Path, help="путь к выгрузке УНФ (Структура.xlsx)")
    parser.add_argument("--apply", action="store_true", help="применить план")
    parser.add_argument("--inbox", type=Path, default=INBOX_ROOT,
                        help="каталог входящих «Номенклатурщик» (источник новых архивов КД)")
    parser.add_argument("--plan-inbox", action="store_true",
                        help="построить план раскладки архивов из входящих (без применения)")
    parser.add_argument("--apply-inbox", action="store_true",
                        help="применить план раскладки архивов из входящих (перемещает файлы)")
    args = parser.parse_args()

    if args.plan:
        if not args.report or not args.root:
            print("Укажите --report и --root для формирования плана.")
            sys.exit(1)
        tree = None
        if args.unf:
            from kd_unf import read_unf
            tree = read_unf(args.unf)
        plan = build_plan_from_report(args.report, Path(args.root), tree)
        print(f"Сформирован план: {len(plan)} операций.")
        for it in plan.items:
            print("  ", it[0], "|", it[1], "->", it[2], (f"| {it[3]}" if it[3] else ""))
        for sk in plan.skipped:
            reason = sk[0]
            path = sk[1] if len(sk) > 1 else ""
            detail = sk[2] if len(sk) > 2 else ""
            line = f"  ! ПРОПУЩЕНО: {detail or reason}"
            if path:
                line += f"  [{path}]"
            print(line)
        print("План НЕ применялся (для применения нужен --apply и пароль).")
        sys.exit(0)

    # --- План раскладки входящих «Номенклатурщик» (--plan-inbox). Только чтение. ---
    if args.plan_inbox:
        if not args.root:
            print("Укажите --root (корень действующего архива) для плана входящих.")
            sys.exit(1)
        from kd_inbox import build_inbox_plan
        from kd_unf import read_unf
        tree = read_unf(args.unf or UNF_REPORT)
        inbox = Path(args.inbox)
        print(f"Каталог входящих: {inbox}")
        if not inbox.exists():
            print(f"Ошибка: каталог входящих не найден: {inbox}")
            sys.exit(1)
        plan_items, unresolved = build_inbox_plan(inbox, Path(args.root), tree)
        from kd_match import find_codes
        print(f"План раскладки входящих: {len(plan_items)} операций переноса.")
        for op in plan_items:
            src_name = str(op[1]).split("\\")[-1].split("/")[-1]
            codes = [c for c, _w in find_codes(src_name)]
            print("  ", op[0], "|", op[1], "->", op[2],
                  (f"| {op[3]}" if op[3] else ""), f"| кодов в имени: {len(codes)}")
        print(f"Нераспознанных (остаются во входящих): {len(unresolved)}")
        for u in unresolved:
            print(f"  ! {u.name}: {u.reason}")
        print("План НЕ применён (для применения подайте план через --apply и пароль).")
        sys.exit(0)

    # --- Применение плана раскладки входящих (--apply-inbox). Меняет диск: пароль-дата. ---
    if args.apply_inbox:
        if not args.root:
            print("Укажите --root (корень действующего архива) для применения входящих.")
            sys.exit(1)
        import datetime
        today = datetime.date.today().strftime("%Y%m%d")
        pwd = input(f"Введите пароль (дата ГГГГММДД, сегодня {today}): ").strip()
        if pwd != today:
            print("Пароль неверен. Работают только автотесты и справка.")
            sys.exit(1)
        from kd_inbox import build_inbox_plan
        from kd_unf import read_unf
        tree = read_unf(args.unf or UNF_REPORT)
        inbox = Path(args.inbox)
        print(f"Каталог входящих: {inbox}")
        if not inbox.exists():
            print(f"Ошибка: каталог входящих не найден: {inbox}")
            sys.exit(1)
        plan_items, unresolved = build_inbox_plan(inbox, Path(args.root), tree)
        if len(plan_items) == 0:
            print("План пуст: нечего переносить (все архивы уже в Плане, либо остались нераспознанные).")
        root = Path(args.root)
        retired_root = root.parent / "Исключенная номенклатура"
        db = Db(root / "stage3_inbox.db")
        plan = Plan(db)
        for it in plan_items:
            plan.add(*it)
        print(f"План входящих для применения: {len(plan)} операций переноса.")
        for op in plan.items:
            print("  ", op[0], "|", op[1], "->", op[2], (f"| {op[3]}" if op[3] else ""))
        print(f"Нераспознанных (остаются во входящих): {len(unresolved)}")
        for u in unresolved:
            print(f"  ! {u.name}: {u.reason}")
        print(f"Корень исключённой: {retired_root}")
        stats = apply_plan(db, plan, confirm=True, retired_root=retired_root)
        print("Готово.")
        print(f"  спланировано: {stats['planned']}")
        print(f"  выполнено:   {stats['done']}")
        print(f"  ошибок:      {stats['errors']}")
        print(f"  конфликтов:  {stats['conflicts']}")
        print(f"  в исключённую: {stats['to_retired']}")
        if stats["errors"]:
            print("Есть ошибки/конфликты — см. журнал stage3_inbox.db.")
            sys.exit(2)
        sys.exit(0)

    # --- Применение плана (--apply). Меняет диск: требуется пароль-дата. ---
    import datetime
    today = datetime.date.today().strftime("%Y%m%d")
    pwd = input(f"Введите пароль (дата ГГГГММДД, сегодня {today}): ").strip()
    if pwd != today:
        print("Пароль неверен. Работают только автотесты и справка.")
        sys.exit(1)
    if not args.report or not args.root:
        print("Укажите --report и --root для применения плана.")
        sys.exit(1)
    tree = None
    if args.unf:
        from kd_unf import read_unf
        tree = read_unf(args.unf)
    root = Path(args.root)
    retired_root = root.parent / "Исключенная номенклатура"
    db = Db(Path(args.report).parent / "stage3_plan.db")
    plan = build_plan_from_report(args.report, root, tree)
    print(f"План для применения: {len(plan)} операций.")
    print(f"Корень исключённой: {retired_root}")
    stats = apply_plan(db, plan, confirm=True, retired_root=retired_root)
    print("Готово.")
    print(f"  спланировано: {stats['planned']}")
    print(f"  выполнено:   {stats['done']}")
    print(f"  ошибок:      {stats['errors']}")
    print(f"  конфликтов:  {stats['conflicts']}")
    print(f"  в исключённую: {stats['to_retired']}")
    if stats["errors"]:
        print("Есть ошибки/конфликты — см. журнал stage3_plan.db (листы или recover).")
        sys.exit(2)
    sys.exit(0)
