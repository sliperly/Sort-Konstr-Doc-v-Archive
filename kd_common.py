"""
Общие настройки и вспомогательные функции проекта «Архив КД».

Все пути и пороги, которые может понадобиться менять, собраны здесь.

Реальные пути (имя сервера, сетевые папки) в репозитории НЕ хранятся: здесь стоят
нейтральные значения по умолчанию. Свои значения задайте в файле kd_local.py рядом с
этим файлом (образец — kd_local.example.py). kd_local.py исключён из git.
"""

import sys
from datetime import datetime
from pathlib import Path

# --- Папки и файлы ---
WORKSPACE = Path(r"C:\NomenklaturaSort")
# Выгрузка универсального отчёта УНФ (справочник «Номенклатура» с кодом родителя).
# Чтобы обновить структуру, положите новую выгрузку на место старой или
# укажите путь ключом --unf.
UNF_REPORT = WORKSPACE / "PriceList" / "Структура.xlsx"
REPORT_DIR = WORKSPACE / "reports"
LOG_DIR = WORKSPACE / "logs"
RUN_LOG = LOG_DIR / "kd_run.log"      # журнал запусков; только дописывается, не перезаписывается

# Корень архива на диске (нужен для оценки длины путей). Это значение-заглушка:
# от его длины зависит оценка длин путей, поэтому задайте настоящий путь в kd_local.py.
ARCHIVE_ROOT = r"\\SERVER\Share\Production\Nomenclature\Ready-nomenclature"

# Каталог входящих «Номенклатурщик» — источник новых архивов КД. Значение-заглушка,
# настоящий путь задаётся в kd_local.py (INBOX_ROOT).
INBOX_ROOT = r"\\SERVER\Share\Production\Nomenclature\Nomenclaturschik"

# Работаем только с этой корневой группой УНФ; остальные корни (Услуги, Материалы и т.д.)
# к архиву КД не относятся.
# Корень задаётся КОДОМ, а не названием: актуальная выгрузка не содержит строку самого
# корня, поэтому при отсутствии записи с этим кодом используется виртуальный корень.
ROOT_GROUP_NAME = "Товары"
ROOT_GROUP_CODE = "НФ-00001903"

# --- Сканирование архива (этап 2) ---
# Файлы, которые не проверяются (имена в нижнем регистре)
IGNORE_NAMES = {"desktop.ini", "thumbs.db", ".ds_store", "readme.txt"}
# Папки, которые пропускаются целиком вместе с вложенными, на любом уровне (в нижнем регистре)
EXCLUDE_DIRS = {"claude outputs", "_хронометраж"}

# --- Пороги проверок названий ---
MAX_FOLDER_NAME = 100     # длиннее — предупреждение о длинном имени папки
MAX_ITEM_NAME = 150       # длиннее — предупреждение о длинном названии изделия
MAX_FOLDER_PATH = 200     # путь папки вместе с корнем архива; длиннее — предупреждение
MAX_FILE_PATH = 259       # полный путь файла; классический предел Windows (MAX_PATH = 260 с завершающим символом)
LONG_PATHS_LIMIT = 32767  # предел «очень длинных путей» Windows (\\?\UNC\... и LongPathsEnabled=1)
FILE_NAME_OVERHEAD = 18   # «НФ-00000000 » + расширение (например, «.7z»)


def long_paths_enabled() -> bool:
    """True, если в Windows включён режим длинных путей (LongPathsEnabled=1).

    При включённом режиме классический предел MAX_PATH (260) снимается для локальных
    и сетевых путей: файлы длиннее 259 символов по-прежнему доступны из Проводника,
    поэтому помечать их как «полный путь слишком длинный» не нужно. На не-Windows
    (где нет реестра) считаем длинные пути разрешёнными.
    """
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            v, _ = winreg.QueryValueEx(k, "LongPathsEnabled")
            return bool(v)
    except Exception:
        return True  # не Windows или ключ не читается — длинных ограничений нет смысла применять

# Темы для раздела «Известные случаи» (названия групп, проверяются на любое написание
# латиницей/кириллицей). Добавляйте свои.
DEFAULT_PROBES = [
    "Со светом",
    "На уголке 40х40 AISI 430",
    "Полка-решетка",
    "Столешница 0.8 AISI 430 (базовый)",
]


def log(*args) -> None:
    """Печатает сообщение и дописывает его в журнал запусков. Не роняет без консоли.

    Сбой записи журнала не должен растворяться молча: он подавляется (иначе простая
    ошибка логирования уронила бы всё сканирование), но печатается в stderr, чтобы не
    теряться (см. ТЗ, требование о видимых ошибках).
    """
    text = " ".join(str(a) for a in args)
    if sys.stdout is not None:
        try:
            print(text)
        except Exception:
            pass
    try:
        RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(RUN_LOG, "a", encoding="utf-8-sig") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
    except OSError as e:
        # Пишем в stderr, но не роняем процесс из-за недоступного журнала.
        try:
            sys.stderr.write(f"[log] не удалось дописать журнал {RUN_LOG}: {e}\n")
        except Exception:
            pass


# --- Локальные настройки ---
# Если рядом лежит kd_local.py, его значения заменяют настройки выше. Задавайте в нём
# каждую константу целиком (производные значения, например UNF_REPORT, сами не пересчитываются).
try:
    from kd_local import *  # noqa: F401,F403
except ImportError:
    pass
