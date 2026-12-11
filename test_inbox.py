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


if __name__ == "__main__":
    unittest.main(verbosity=2)