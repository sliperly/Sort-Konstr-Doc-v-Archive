"""Обход архива на диске. Только чтение: ничего не создаёт, не переносит и не удаляет."""

import os
import platform
from dataclasses import dataclass
from pathlib import Path

from kd_common import EXCLUDE_DIRS, IGNORE_NAMES

# Расширения, которые приложение считает архивом КД (ТЗ 6.1). Всё прочее — не архив
# и на этапе 3 не переносится как архив, а показывается в отчёте как «лишнее».
ARCHIVE_EXTS = {".rar", ".zip", ".7z"}


@dataclass
class DiskFile:
    name: str
    folder: str      # относительно корня архива, "" — сам корень, разделитель "/"
    size: int
    mtime: float
    is_archive: bool = None   # True — .rar/.zip/.7z, False — прочее расширение


@dataclass
class ScanResult:
    root: Path
    files: list
    folders: list      # относительные пути всех папок (включая пустые), без корня
    excluded: list     # исключённые папки (EXCLUDE_DIRS)
    errors: list       # (путь, текст ошибки) для папок, которые не удалось прочитать


def long_path(p) -> str:
    """Обход ограничения Windows в 260 символов (в том числе для сетевых UNC-путей)."""
    p = Path(p)
    if platform.system() != "Windows":
        return str(p)
    resolved = str(p.resolve())
    if resolved.startswith("\\\\?\\"):
        return resolved
    if resolved.startswith("\\\\"):
        return "\\\\?\\UNC\\" + resolved.lstrip("\\")
    return "\\\\?\\" + resolved


def scan_archive(root: Path) -> ScanResult:
    """Рекурсивно обходит архив. Служебные файлы и исключённые папки пропускаются."""
    root_lp = long_path(root)
    result = ScanResult(root=root, files=[], folders=[], excluded=[], errors=[])

    def on_error(err):
        result.errors.append((str(getattr(err, "filename", "")), str(err)))

    for dirpath, dirs, names in os.walk(root_lp, onerror=on_error):
        rel = os.path.relpath(dirpath, root_lp)
        folder = "" if rel == "." else rel.replace("\\", "/")
        if folder:
            result.folders.append(folder)

        kept = []
        for d in dirs:
            if d.lower() in EXCLUDE_DIRS:
                result.excluded.append(f"{folder}/{d}" if folder else d)
            else:
                kept.append(d)
        dirs[:] = kept            # изменение на месте отсекает обход исключённых папок

        for name in names:
            if name.lower() in IGNORE_NAMES or name.startswith("~$"):
                continue
            try:
                st = os.stat(os.path.join(dirpath, name))
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                size, mtime = 0, 0.0
            ext = os.path.splitext(name)[1].lower()
            result.files.append(DiskFile(name=name, folder=folder, size=size, mtime=mtime,
                                         is_archive=ext in ARCHIVE_EXTS))
    return result
