# -*- coding: utf-8 -*-
"""
Тесты этапа 3. Запуск:  python test_stage3.py
Всё создаётся во временной папке; ваш архив и выгрузки не читаются.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kd_stage3 import (OP_FOLDER_RENAME, OP_MOVE, OP_RENAME, OP_TO_RETIRED, Db, Plan,
                       apply_plan, article_from_name, build_plan_from_report,
                       find_code_by_article, is_retired_name, recover, retired_target, safe_move)

import openpyxl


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

    def test_to_retired_same_code_adds_suffix(self):
        """Несколько файлов одного кода в Исключённую в один прогон — не должны
        конфликтовать по имени: второму/третьему добавляется _NNN."""
        d = Path(tempfile.mkdtemp())
        retired = d / "Исключенная номенклатура"
        src_dir = d / "Готовая номенклатура" / "Зонты"
        src_dir.mkdir(parents=True)
        code = "НФ-00015502"
        names = ["Зонт 1250.7z", "Зонт 2100.7z", "Зонт 3000.7z"]
        for i, n in enumerate(names):
            (src_dir / n).write_bytes(b"x" * i)
        db = Db(d / "log.db")
        plan = Plan(db)
        folder = "Зонты"
        for n in names:
            dst = retired_target(retired, folder, n, code)  # одинаковый на этапе плана
            plan.add(OP_TO_RETIRED, str(src_dir / n), str(dst), code=code)
        res = apply_plan(db, plan, confirm=True, retired_root=retired)
        self.assertEqual(res["errors"], 0, f"ошибки: {res}")
        # все три файла в Исключённой, имена различаются суффиксом
        files = {p.name for p in retired.rglob("*") if p.is_file()}
        self.assertEqual(len(files), 3, f"файлы в Исключённой: {files}")
        self.assertTrue(any(n.endswith("_001.7z") for n in files))
        self.assertTrue(any(n.endswith("_002.7z") for n in files))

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


class BuildPlanTests(unittest.TestCase):
    """Проверка, что build_plan_from_report формирует операцию переименования папки
    по строке «Предложения по папкам» с выбранным значением «Имя (НФ-код)»."""

    def _make_report(self, d: Path):
        p = d / "report.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Предложения по папкам"
        ws.append(["Путь на диске", "Предлагаемая группа", "Код группы", "Уверенность",
                   "Основание", "Варианты (имя + код)", "Выбор"])
        ws.append(["Номенклатура ДОДО/Мебель Додо/EasySpot/Столы", "", "", "",
                   "", "1.1. Столы (НФ-00006830)", "1.1. Столы (НФ-00006830)"])
        ws.append(["Номенклатура ДОДО/Мебель Додо/EasySpot/Пусто", "", "", "",
                   "", "Удалить", ""])
        wb.save(p)
        return p

    def _stub_tree(self):
        class N:
            def __init__(self, code, name, parent=None, is_group=True):
                self.code = code; self.name = name; self.parent = parent; self.is_group = is_group
        # дерево: корень -> EasySpot -> "1.1. Столы" + изделие в нём
        r = N("root", "Номенклатура ДОДО")
        es = N("es", "Мебель Додо", r.code)
        st = N("НФ-00006830", "1.1. Столы", es.code)
        item = N("НФ-00029725", "Вешалка 3 крючка", st.code, is_group=False)
        # to let group_path walk via parent codes, nodes keyed by code with .parent as parent CODE
        nodes = {r.code: r, es.code: es, st.code: st, item.code: item}
        nodes[r.code].parent = None
        class Tree: pass
        t = Tree(); t.nodes = nodes
        return t

    def test_folder_rename_from_choice(self):
        d = Path(tempfile.mkdtemp())
        report = self._make_report(d)
        tree = self._stub_tree()
        db = Db(d / "stage3_plan.db")
        import kd_stage3 as S
        plan = build_plan_from_report(str(report), Path(d), tree)
        ops = [it for it in plan.items if it[0] == OP_FOLDER_RENAME]
        self.assertEqual(len(ops), 1, f"ожидали 1 переименование, получили {len(ops)}: {plan.items}{plan.skipped}")
        self.assertTrue("1.1. Столы" in ops[0][2])
        # пустая (без выбора) строка не должна породить удаление
        self.assertEqual([it for it in plan.items if it[0].startswith("удаление")], [])

    def test_rename_code_not_at_start(self):
        """Файл с видом «код не в начале имени файла» должен переименоваться на месте
        в формат «НФ-код Название» (код в имени есть, но не в начале)."""
        d = Path(tempfile.mkdtemp())
        group_dir = d / "Столы"
        group_dir.mkdir(parents=True)
        src = group_dir / "Вешалка 3 крючка (НФ-00029725).rar"
        src.write_bytes(b"x")
        p = d / "report.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Файлы"
        ws.append(["Серьёзность", "Вид", "Файл", "Папка на диске", "Статус папки", "Код",
                   "Ожидаемая папка", "Подробности", "Рекомендация", "Размер КБ", "Изменён"])
        ws.append(["инфо", "код не в начале имени файла", "Вешалка 3 крючка (НФ-00029725).rar",
                   "Столы", "совпадает", "НФ-00029725", "Столы",
                   "формат имени: «НФ-XXXXXXXX Название из УНФ»",
                   "НФ-00029725 Вешалка 3 крючка.rar", 1, "2026-01-01 10:00"])
        wb.save(p)
        db = Db(d / "log.db")
        plan = build_plan_from_report(str(p), Path(d), self._stub_tree())
        renames = [it for it in plan.items if it[0] == OP_RENAME]
        self.assertEqual(len(renames), 1, f"ожидали 1 переименование, получили {len(renames)}: {plan.items}{plan.skipped}")
        self.assertEqual(Path(renames[0][1]).name, "Вешалка 3 крючка (НФ-00029725).rar")
        self.assertEqual(Path(renames[0][2]).name, "НФ-00029725 Вешалка 3 крючка.rar")

    def test_rename_name_differs_from_unf(self):
        """Файл с видом «название в имени файла отличается от УНФ» (код есть, старое название)
        должен переименоваться на месте в актуальное имя из УНФ."""
        d = Path(tempfile.mkdtemp())
        group_dir = d / "Столы"
        group_dir.mkdir(parents=True)
        src = group_dir / "НФ-00029725 Вешалка старая.rar"
        src.write_bytes(b"x")
        p = d / "report.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Файлы"
        ws.append(["Серьёзность", "Вид", "Файл", "Папка на диске", "Статус папки", "Код",
                   "Ожидаемая папка", "Подробности", "Рекомендация", "Размер КБ", "Изменён"])
        ws.append(["инфо", "название в имени файла отличается от УНФ",
                   "НФ-00029725 Вешалка старая.rar",
                   "Столы", "совпадает", "НФ-00029725", "Столы",
                   "формат имени: «НФ-XXXXXXXX Название из УНФ»",
                   "НФ-00029725 Вешалка 3 крючка.rar", 1, "2026-01-01 10:00"])
        wb.save(p)
        db = Db(d / "log.db")
        plan = build_plan_from_report(str(p), Path(d), self._stub_tree())
        renames = [it for it in plan.items if it[0] == OP_RENAME]
        self.assertEqual(len(renames), 1, f"ожидали 1 переименование, получили {len(renames)}: {plan.items}{plan.skipped}")
        self.assertEqual(Path(renames[0][1]).name, "НФ-00029725 Вешалка старая.rar")
        self.assertEqual(Path(renames[0][2]).name, "НФ-00029725 Вешалка 3 крючка.rar")

    # ═════════════════════════════════════════════════════════════════════════
    #  ТЕСТЫ ОТКЛЮЧЁННОГО МЕХАНИЗМА ДЛИНЫ ПУТИ — ЗАКОММЕНТИРОВАНЫ см. kd_stage3
    #  («МЕХАНИЗМ СОКРАЩЕНИЯ ИМЕНИ / ОЦЕНКИ ДЛИНЫ ПУТИ — ОТКЛЮЧЁН»).
    #  Длина пути больше не ограничивает структуру, поэтому эти сценарии
    #  (сокращение имени по хвосту и защита от отката) больше не применимы.
    #  Восстановить из истории git при необходимости.
    # ═════════════════════════════════════════════════════════════════════════
    #   def test_truncate_long_path_keeps_code(self):
    #       """Для файла с видом «полный путь слишком длинный» имя сокращается по хвосту:
    #       сохраняются код НФ и расширение, полный путь влезает в предел MAX_FILE_PATH."""
    #       from kd_common import MAX_FILE_PATH
    #       d = Path(tempfile.mkdtemp())
    #       group_dir = Path(tempfile.mkdtemp())
    #       folder_name = "Д" * 150
    #       sub = group_dir / folder_name
    #       sub.mkdir(parents=True)
    #       long_unf_name = "Вешалка 3 крючка ... не помещается в полный путь Windows надо сократить"
    #       src = sub / f"НФ-00029725 {long_unf_name}.rar"
    #       src.write_bytes(b"x")
    #       p = group_dir / "report.xlsx"
    #       wb = openpyxl.Workbook()
    #       ws = wb.active
    #       ws.title = "Файлы"
    #       ws.append(["Серьёзность", "Вид", "Файл", "Папка на диске", "Статус папки", "Код",
    #                  "Ожидаемая папка", "Подробности", "Рекомендация", "Размер КБ", "Изменён"])
    #       ws.append(["предупреждение", "полный путь слишком длинный",
    #                  src.name, folder_name, "совпадает", "НФ-00029725", "",
    #                  "полный путь файла длинный", "сократить имя", 1, "2026-01-01 10:00"])
    #       wb.save(p)
    #       db = Db(d / "log.db")
    #       class N:
    #           def __init__(s, code, name, parent=None, is_group=True):
    #               s.code = code; s.name = name; s.parent = parent; s.is_group = is_group
    #       r = N("root", "Root"); it = N("НФ-00029725", long_unf_name, "root", False)
    #       class Tree: pass
    #       tree = Tree(); tree.nodes = {r.code: r, it.code: it}; r.parent = None
    #       plan = build_plan_from_report(str(p), group_dir, tree)
    #       renames = [it for it in plan.items if it[0] == OP_RENAME]
    #       self.assertEqual(len(renames), 1, f"ожидали 1 переименование: {plan.items}{plan.skipped}")
    #       new_name = Path(renames[0][2]).name
    #       self.assertTrue(new_name.startswith("НФ-00029725"), new_name)
    #       self.assertTrue(new_name.endswith(".rar"), new_name)
    #       full_len = len(str(group_dir)) + 1 + len(folder_name) + 1 + len(new_name)
    #       self.assertLessEqual(full_len, MAX_FILE_PATH, f"путь {full_len} > {MAX_FILE_PATH}: {new_name}")
    #
    #   def test_no_rollback_of_shortened_long_path(self):
    #       """Файл с намеренно сокращённым именем (путь до него длинный) НЕ переименовывается
    #       обратно в полное имя из УНФ, если это снова делает путь длиннее предела."""
    #       from kd_common import MAX_FILE_PATH
    #       d = Path(tempfile.mkdtemp())
    #       group_dir = Path(tempfile.mkdtemp())
    #       folder_name = "Д" * 200
    #       sub = group_dir / folder_name
    #       sub.mkdir(parents=True)
    #       cur = sub / "НФ-00029725 Вешалка.rar"
    #       cur.write_bytes(b"x")
    #       p = group_dir / "report.xlsx"
    #       wb = openpyxl.Workbook()
    #       ws = wb.active
    #       ws.title = "Файлы"
    #       ws.append(["Серьёзность", "Вид", "Файл", "Папка на диске", "Статус папки", "Код",
    #                  "Ожидаемая папка", "Подробности", "Рекомендация", "Размер КБ", "Изменён"])
    #       ws.append(["предупреждение", "название в имени файла отличается от УНФ",
    #                  cur.name, folder_name, "совпадает", "НФ-00029725", "",
    #                  "имя отличается", "переименовать", 1, "2026-01-01 10:00"])
    #       wb.save(p)
    #       db = Db(d / "log.db")
    #       class N:
    #           def __init__(s, code, name, parent=None, is_group=True):
    #               s.code=code; s.name=name; s.parent=parent; s.is_group=is_group
    #       r = N("root", "Root")
    #       long_unf_name = "Вешалка 3 крючка ... не помещается"
    #       it = N("НФ-00029725", long_unf_name, "root", False)
    #       class Tree: pass
    #       tree = Tree(); tree.nodes = {r.code: r, it.code: it}; r.parent = None
    #       with patch("kd_stage3.long_paths_enabled", return_value=False):
    #           plan = build_plan_from_report(str(p), group_dir, tree)
    #       renames = [q for q in plan.items if q[0] == OP_RENAME]
    #       self.assertEqual(len(renames), 0, f"не должно быть переименования-отката: {renames}")
    #       joined = " ".join(str(t) for t in plan.skipped)
    #       self.assertIn("полное имя из УНФ не помещается", joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)