# -*- coding: utf-8 -*-
"""
Тесты режима «Номенклатурщик» (kd_inbox). Запуск: python test_inbox.py
Всё создаётся во временной папке; реальные каталоги входящих не читаются.
"""

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from kd_inbox import build_inbox_plan
from kd_stage3 import OP_MOVE
from kd_unf import Node, Tree


def _make_zip(path, inner_name):
    """Создаёт .zip-архив с одним файлом inner_name, чтобы detect_code_inside_archive
    мог прочитать его оглавление без распаковки."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(inner_name, "dummy")


def _node(code, name, parent, is_group, article=None):
    return Node(code=code, name=name, parent=parent, is_group=is_group,
                invalid=False, no_price=False, row=0, article=article)


class InboxPlanTests(unittest.TestCase):
    def _tree(self):
        """Небольшое реальное дерево УНФ: «Товары» -> «Столы» -> изделие с артикулом."""
        t = Tree()
        root = _node("НФ-00001903", "Товары", None, True)
        g = _node("НФ-00000001", "Столы", "НФ-00001903", True)
        it = _node("НФ-00000002", "Стол производственный", "НФ-00000001", False,
                   article="СС-1.0х0.7х0.85-01.00.000")
        t.nodes = {root.code: root, g.code: g, it.code: it}
        t.finalize()
        return t

    def test_plan_by_code_in_name(self):
        """Архив с кодом НФ в имени -> переносится в папку по структуре УНФ."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        f = inbox / "НФ-00000002 Стол.rar"
        f.write_bytes(b"x")
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0][0], OP_MOVE)
        # целевая папка = группа изделия (как у архива: файл кладётся в папку своей группы).
        self.assertEqual(Path(plans[0][2]).parent.name, "Столы")
        self.assertEqual(len(unresolved), 0)

    def test_plan_by_article_inside_zip(self):
        """Архив без кода в имени, но с артикулом внутри -> распознаётся и переносится."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        f = inbox / "Стол какой-то.zip"
        _make_zip(str(f), "СС-1.0х0.7х0.85-01.00.000 _ Стол.rar")
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0][3], "НФ-00000002")
        self.assertEqual(Path(plans[0][2]).parent.name, "Столы")
        self.assertEqual(len(unresolved), 0)

    def test_unrecognized_stays(self):
        """Архив без кода и без совпадающего артикула -> остаётся во входящих."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        f = inbox / "Непонятный архив.7z"
        f.write_bytes(b"x")   # не zip/rar/7z валидный -> не распознается
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 0)
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0].name, "Непонятный архив.7z")

    def test_archive_ext_not_archive(self):
        """Файл не-архив в входящих -> в нераспознанные (не переносится как архив)."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        (inbox / "note.pdf").write_bytes(b"%PDF")
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 0)
        self.assertEqual(len(unresolved), 1)
        self.assertIn("не архив", unresolved[0].reason)

    def test_plan_by_article_in_name(self):
        """Архив без кода НФ, но с артикулом в имени файла -> распознаётся по артикулу из имени."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        f = inbox / "СС-1.0х0.7х0.85-01.00.000 _ Стол кондитерский.7z"
        f.write_bytes(b"x")   # не действительный архив, но артикул берётся из имени (архив не открывается)
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0][3], "НФ-00000002")
        self.assertEqual(Path(plans[0][2]).parent.name, "Столы")
        self.assertEqual(len(unresolved), 0)

    def test_two_codes_in_name_stays(self):
        """Архив с двумя кодами НФ в имени -> отправляется в корзину «Ошибки» (не раскладывается)."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        (inbox / "НФ-00000002 НФ-00000003 Двойной.7z").write_bytes(b"x")
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        # двухкодовый не раскладывается: остаётся в нераспознанных, но план переноса в Ошибки есть
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(unresolved), 0)
        # целевая папка переноса — «Ошибки» в корне входящих
        dst = plans[0][2]
        self.assertTrue(str(Path(dst)).replace("\\", "/").endswith("/Ошибки/НФ-00000002 НФ-00000003 Двойной.7z"))

    def test_errors_folder_not_processed(self):
        """Файлы из папки «Ошибки» во входящих не раскладываются (корзина для неразобранного)."""
        inbox = Path(tempfile.mkdtemp())
        archive_root = Path(tempfile.mkdtemp())
        err = inbox / "Ошибки"
        err.mkdir()
        # даже с кодом в имени — не переносится, остаётся в «Ошибки»
        (err / "НФ-00000002 Стол.rar").write_bytes(b"x")
        plans, unresolved = build_inbox_plan(inbox, archive_root, self._tree())
        self.assertEqual(len(plans), 0)
        self.assertEqual(len(unresolved), 1)
        self.assertIn("Ошибки", unresolved[0].reason)

    # ═════════════════════════════════════════════════════════════════════════
    #  ТЕСТ ОТКЛЮЧЁННОГО МЕХАНИЗМА ДЛИНЫ ПУТИ — ЗАКОММЕНТИРОВАН (см. kd_stage3
    #  «МЕХАНИЗМ СОКРАЩЕНИЯ ИМЕНИ / ОЦЕНКИ ДЛИНЫ ПУТИ — ОТКЛЮЧЁН»).
    #  Архивы переносятся без сокращения имени, т.к. длина пути не ограничивает
    #  создание структуры папок по УНФ. Восстановить из git при необходимости.
    # ═════════════════════════════════════════════════════════════════════════
    # def test_long_path_name_shortened(self):
    #     """Архив с кодом, но целевой путь >259 (длинный корень) -> имя сокращается, файл переносится."""
    #     inbox = Path(tempfile.mkdtemp())
    #     long_root = Path(r"C:\\" + "Д" * 180)  # ~182 символа корень, не создаётся на диске (dry-run)
    #     long_name = "НФ-00000002 " + "полка очень длинное название для проверки сокращения при переносе " * 3 + ".7z"
    #     src = inbox / long_name
    #     src.write_bytes(b"x")
    #     with patch("kd_stage3.long_paths_enabled", return_value=False):
    #         plans, unresolved = build_inbox_plan(inbox, long_root, self._tree())
    #     self.assertEqual(len(unresolved), 0, f"ожидали 0 нераспознанных, получили: {unresolved}")
    #     self.assertEqual(len(plans), 1)
    #     dst_name = Path(plans[0][2]).name
    #     self.assertLess(len(dst_name), len(long_name))
    #     full = len(str(long_root)) + 1 + len("Столы") + 1 + len(dst_name)
    #     self.assertLessEqual(full, 259)


if __name__ == "__main__":
    unittest.main(verbosity=2)