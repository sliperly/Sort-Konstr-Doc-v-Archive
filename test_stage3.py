# -*- coding: utf-8 -*-
"""
Тесты этапа 3. Запуск:  python test_stage3.py
Всё создаётся во временной папке; ваш архив и выгрузки не читаются.
"""

import tempfile
import unittest
from pathlib import Path

from kd_stage3 import (OP_FOLDER_RENAME, OP_MOVE, OP_RENAME, OP_TO_RETIRED, Db, Plan,
                       apply_plan, article_from_name, find_code_by_article, is_retired_name,
                       recover, safe_move)


class ArticleTests(unittest.TestCase):
    def test_article_extraction(self):
        self.assertEqual(article_from_name("СКСП-1.4х0.7х0.85-01.00.000 _ Стол.7z"),
                         "СКСП-1.4х0.7х0.85-01.00.000")
        self.assertEqual(article_from_name("!ВМ-Р-КУ430-С304-СМ-425х500х300-2С-1.0х0.7х0.85-01.00.000.7z"),
                         "ВМ-Р-КУ430-С304-СМ-425х500х300-2С-1.0х0.7х0.85-01.00.000")
        self.assertEqual(article_from_name("Ванна моечная обычная.7z"), "")
        self.assertEqual(article_from_name("ЗВПК 2000х900х400.7z"), "")

    def test_retired_name(self):
        self.assertTrue(is_retired_name("!СКСП.7z"))
        self.assertTrue(is_retired_name("XX ванна.7z"))
        self.assertTrue(is_retired_name("хх стол.zip"))
        self.assertTrue(is_retired_name("!!!важная.7z"))
        self.assertFalse(is_retired_name("СКСП-1.4.7z"))
        self.assertFalse(is_retired_name("Ванна.7z"))

    def test_find_code_by_article_unambiguous(self):
        class N:  # заглушка узла
            pass
        class Tree:
            def __init__(self, nodes): self.nodes = nodes
        n1 = N(); n1.code = "НФ-00003451"; n1.article = "ПДСВ-0.9х0.5х0.3-01.00.000"; n1.is_group = False
        n2 = N(); n2.code = "НФ-00010539"; n2.article = "ЗВПКС-0.95х0.9х0.4-01.00.000"; n2.is_group = False
        tree = Tree({"НФ-00003451": n1, "НФ-00010539": n2})
        self.assertEqual(find_code_by_article("ПДСВ-0.9х0.5х0.3-01.00.000 _ Подтоварник.7z", tree), "НФ-00003451")
        self.assertEqual(find_code_by_article("ЗВПКС-0.95х0.9х0.4-01.00.000 _ Зонт.zip", tree), "НФ-00010539")
        # неоднозначно / нет артикула -> пусто
        self.assertEqual(find_code_by_article("Обычное имя.7z", tree), "")


class MoveTests(unittest.TestCase):
    def test_safe_move_ok(self):
        d = Path(tempfile.mkdtemp())
        src = d / "a.7z"; src.write_text("x")
        dst = d / "b.7z"
        safe_move(src, dst)
        self.assertFalse(src.exists())
        self.assertTrue(dst.exists())

    def test_safe_move_no_overwrite(self):
        d = Path(tempfile.mkdtemp())
        src = d / "a.7z"; src.write_text("x")
        dst = d / "b.7z"; dst.write_text("y")
        with self.assertRaises(FileExistsError):
            safe_move(src, dst)
        self.assertTrue(src.exists())   # не удалён
        self.assertEqual(dst.read_text(), "y")  # не перезаписан


class PlanTests(unittest.TestCase):
    def test_apply_plan_no_confirm(self):
        d = Path(tempfile.mkdtemp())
        db = Db(d / "log.db")
        plan = Plan(db)
        plan.add(OP_MOVE, str(d / "a.7z"), str(d / "b.7z"), code="НФ-1")
        res = apply_plan(db, plan, confirm=False)
        self.assertEqual(res, {"planned": 1, "done": 0, "errors": 0, "conflicts": 0, "to_retired": 0})
        # ничего не перемещено
        self.assertFalse((d / "b.7z").exists())

    def test_apply_plan_confirm(self):
        d = Path(tempfile.mkdtemp())
        src = d / "a.7z"; src.write_text("x")
        db = Db(d / "log.db")
        plan = Plan(db)
        plan.add(OP_MOVE, str(src), str(d / "b.7z"), code="НФ-1")
        res = apply_plan(db, plan, confirm=True)
        self.assertEqual(res["done"], 1)
        self.assertTrue((d / "b.7z").exists())
        # статус в базе
        st = db.conn.execute("SELECT status FROM operations WHERE id=1").fetchone()[0]
        self.assertEqual(st, "done")

    def test_apply_plan_conflict_error(self):
        d = Path(tempfile.mkdtemp())
        src = d / "a.7z"; src.write_text("x")
        dst = d / "b.7z"; dst.write_text("y")
        db = Db(d / "log.db")
        plan = Plan(db)
        plan.add(OP_MOVE, str(src), str(dst), code="НФ-1")
        res = apply_plan(db, plan, confirm=True)
        self.assertEqual(res["errors"], 1)
        self.assertEqual(res["conflicts"], 1)
        self.assertTrue(src.exists())   # источник не тронут
        self.assertEqual(dst.read_text(), "y")  # цель не перезаписана

    def test_recover(self):
        d = Path(tempfile.mkdtemp())
        src = d / "a.7z"; src.write_text("x")
        db = Db(d / "log.db")
        plan = Plan(db)
        plan.add(OP_MOVE, str(src), str(d / "b.7z"), code="НФ-1")
        plan.build_sqlite()
        oid = db.conn.execute("SELECT id FROM operations WHERE status='planned'").fetchone()[0]
        db.mark_started(oid)  # началась, но не выполнена
        stale = recover(db)
        # источник есть, цели нет -> операция осталась для повтора (stale=1), статус 'started'
        self.assertEqual(len(stale), 1)
        st = db.conn.execute("SELECT status FROM operations WHERE id=?", (oid,)).fetchone()[0]
        self.assertEqual(st, "started")


if __name__ == "__main__":
    unittest.main(verbosity=2)