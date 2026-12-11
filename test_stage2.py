"""
Тесты этапа 2. Запуск:  python test_stage2.py
Всё создаётся во временной папке; ваш архив и ваши выгрузки не читаются.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kd_disk import scan_archive
from kd_match import (ROOT, ROOT_LABEL, STATUS_AMBIG, STATUS_CHARS, STATUS_INSIDE, STATUS_NONE, STATUS_OK,
                      STATUS_PUNCT, NameSuggester, analyze_folders, build_expected, classify_files, find_codes)
from kd_stage1 import build_scope, group_metrics
from kd_unf import read_unf
from test_stage1 import make_report

LAT_C = "C"      # латинская C (U+0043), выглядит как русская «С»

UNF = [
    ("Товары", None, True, "НФ-00001903", False),
    ("Услуги", None, True, "НФ-00000002", False),
    ("Мойки", "НФ-00001903", True, "НФ-00000010", False),
    ("На уголке 40х40", "НФ-00000010", True, "НФ-00000011", False),
    ("Со светом", "НФ-00000011", True, "НФ-00000012", False),
    ("Столы", "НФ-00001903", True, "НФ-00000020", False),
    ("Со светом", "НФ-00000020", True, "НФ-00000021", False),
    ("Архив", "НФ-00001903", True, "НФ-00000030", False),            # две группы «Архив» под одним родителем
    ("Архив", "НФ-00001903", True, "НФ-00000031", False),
    ("Электрика / сантехника", "НФ-00001903", True, "НФ-00000040", False),
    ("Устаревшее", "НФ-00001903", True, "НФ-00000050", False),
    ("Полка-решетка", "НФ-00000020", True, "НФ-00000060", False),   # папки на диске нет
    ("Мойка большая 600х600", "НФ-00000012", False, "НФ-00000100", False),
    ("Стол светлый", "НФ-00000021", False, "НФ-00000101", False),
    ("Стол тёмный", "НФ-00000021", False, "НФ-00000102", True),     # недействительное
    ("Кабель силовой", "НФ-00000040", False, "НФ-00000103", False),
    ("Старьё", "НФ-00000050", False, "НФ-00000104", True),
    ("Стол на кухню 1100х705х850", "НФ-00000020", False, "НФ-00000105", False),
    ("Работа сварщика", "НФ-00000002", False, "НФ-00000200", False),   # вне «Товары»
    ("Полка 500", "НФ-00000060", False, "НФ-00000210", False),
]


def touch(root: Path, folder: str, name: str):
    d = root / folder if folder else root
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("x")


def build_archive() -> Path:
    root = Path(tempfile.mkdtemp()) / "archive"
    root.mkdir()
    touch(root, "Мойки/На уголке 40х40/Со светом", "НФ-00000100 Мойка большая 600х600.7z")      # всё верно
    touch(root, f"{LAT_C}толы/Со светом", "НФ-00000101 Стол светлый.7z")                         # папка с латинской C
    touch(root, "Столы/Со светом", "НФ-00000100 Мойка большая 600х600.7z")                       # не на месте + дубль кода
    touch(root, "Столы/Со светом", "Мойка большая 600x600.rar")                                  # нет кода
    touch(root, "Столы", "Стол на кухню (НФ-00000105).7z")                                       # код не в начале
    touch(root, "Столы", "НФ-00000999 неизвестный.7z")                                           # код не найден
    touch(root, "Столы", "НФ-00000100 и НФ-00000101.7z")                                         # два кода
    touch(root, "Столы", "HФ-00000105 Стол на кухню 1100х705х850.7z")                            # латинская H в коде
    touch(root, "Столы/Со светом", "НФ-00000102 Стол тёмный.7z")                                  # недействительное
    touch(root, "Столы", "НФ-00000200 Работа сварщика.7z")                                        # не «Товары»
    touch(root, "Электрика, сантехника", "НФ-00000103 Кабель силовой.7z")                        # название с «/» в УНФ
    touch(root, "Лишняя папка/старая", "НФ-00000105 Стол на кухню 1100х705х850.7z")              # папка не из структуры
    touch(root, "Лишняя папка", "Просто файл.rar")
    (root / "Архив").mkdir()
    touch(root, "Claude outputs", "x.txt")                                                        # исключена
    touch(root, "", "НФ-00000101 Стол светлый.7z")                                                # в корне
    touch(root, "", "desktop.ini")                                                                # служебный
    return root


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = read_unf(make_report(UNF))
        cls.root_codes, cls.scope = build_scope(cls.tree)
        cls.metrics = group_metrics(cls.tree, cls.scope)
        cls.exp = build_expected(cls.tree, cls.scope, cls.root_codes, cls.metrics)
        cls.archive = build_archive()
        cls.scan = scan_archive(cls.archive)
        cls.info, cls.collisions, cls.missing = analyze_folders(cls.scan.folders, cls.scan.files, cls.exp)
        cls.findings, cls.stats, cls.by_code = classify_files(
            cls.scan.files, cls.tree, cls.scope, cls.root_codes, cls.exp, cls.info, NameSuggester(cls.scope))

    def kinds_for(self, name):
        return {f.kind for f in self.findings if f.file.name == name}


class ScanTests(Base):
    def test_excluded_and_service_files_skipped(self):
        self.assertIn("Claude outputs", self.scan.excluded)
        self.assertFalse(any(f.name == "desktop.ini" for f in self.scan.files))
        self.assertFalse(any(f.folder.startswith("Claude outputs") for f in self.scan.files))

    def test_empty_folders_are_listed(self):
        self.assertIn("Архив", self.scan.folders)

    def test_archive_ext_marking(self):
        # В тестовом архиве почти всё .7z/.rar — это архивы; отметка is_archive=True для них.
        for f in self.scan.files:
            self.assertTrue(f.is_archive, f"ожидался архив: {f.name}")
        # файл «Просто файл.rar» — архив, а не-архивов в базовом наборе нет


class FolderTests(Base):
    def test_statuses(self):
        s = {p: i.status for p, i in self.info.items()}
        self.assertEqual(s["Мойки"], STATUS_OK)
        self.assertEqual(s["Мойки/На уголке 40х40/Со светом"], STATUS_OK)
        self.assertEqual(s[f"{LAT_C}толы"], STATUS_CHARS)
        self.assertEqual(s["Электрика, сантехника"], STATUS_PUNCT)
        self.assertEqual(s["Лишняя папка"], STATUS_NONE)
        self.assertEqual(s["Лишняя папка/старая"], STATUS_INSIDE)
        self.assertEqual(s["Архив"], STATUS_AMBIG)

    def test_one_group_two_folders_is_collision(self):
        self.assertEqual(len(self.collisions), 1)
        self.assertTrue(self.info["Столы"].dup_note)
        self.assertTrue(self.info[f"{LAT_C}толы"].dup_note)
        self.assertIn("«" + LAT_C + "толы»", self.info["Столы"].dup_note)

    def test_difference_is_explained_with_unicode_code(self):
        self.assertIn("U+0043", self.info[f"{LAT_C}толы"].detail)
        self.assertIn("Столы", self.info[f"{LAT_C}толы"].suggestion)

    def test_children_of_variant_folder_still_match(self):
        self.assertEqual(self.info[f"{LAT_C}толы/Со светом"].status, STATUS_OK)
        self.assertEqual(self.info[f"{LAT_C}толы/Со светом"].codes, ["НФ-00000021"])

    def test_same_name_in_different_branches_resolved_by_parent(self):
        self.assertEqual(self.info["Мойки/На уголке 40х40/Со светом"].codes, ["НФ-00000012"])
        self.assertEqual(self.info["Столы/Со светом"].codes, ["НФ-00000021"])

    def test_missing_expected_folder(self):
        titles = {"/".join(g.parts) for g in self.missing}
        self.assertIn("Столы/Полка-решетка", titles)
        self.assertNotIn("Устаревшее", titles)     # в группе только недействительные изделия

    def test_file_counts(self):
        self.assertEqual(self.info["Лишняя папка"].files_direct, 1)
        self.assertEqual(self.info["Лишняя папка"].files_total, 2)

    def test_folder_suggestion_for_typo(self):
        exp = self.exp
        codes, level = exp.match_segment([ROOT], "мойки")
        self.assertEqual((codes, level), (["НФ-00000010"], 1))      # отличается только регистром
        codes, level = exp.match_segment([ROOT], "Мойки")
        self.assertEqual(level, 0)


class FileTests(Base):
    def test_correct_file_has_no_findings(self):
        self.assertEqual(self.kinds_for("НФ-00000100 Мойка большая 600х600.7z") - {"файл не на своём месте"}, set())

    def test_misplaced_file(self):
        found = [f for f in self.findings if f.kind == "файл не на своём месте"
                 and f.file.name == "НФ-00000100 Мойка большая 600х600.7z"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].expected_folder, "Мойки/На уголке 40х40/Со светом")
        self.assertIn("Столы/Со светом", found[0].detail)

    def test_file_in_root_and_in_unknown_folder(self):
        root_file = [f for f in self.findings if f.kind == "файл не на своём месте" and f.file.folder == ""]
        self.assertEqual(len(root_file), 1)
        self.assertIn("корне", root_file[0].detail)
        unknown = [f for f in self.findings if f.kind == "файл не на своём месте" and f.file.folder == "Лишняя папка/старая"]
        self.assertEqual(len(unknown), 1)
        self.assertIn("нет в структуре", unknown[0].detail)

    def test_file_without_code_gets_candidates(self):
        f = [x for x in self.findings if x.kind == "нет кода НФ" and x.file.name == "Мойка большая 600x600.rar"][0]
        self.assertIn("НФ-00000100", f.suggestion)
        plain = [x for x in self.findings if x.kind == "нет кода НФ" and x.file.name == "Просто файл.rar"][0]
        self.assertIn("не найдено", plain.suggestion)

    def test_unknown_code_two_codes_and_latin_h(self):
        self.assertIn("код не найден в УНФ", self.kinds_for("НФ-00000999 неизвестный.7z"))
        self.assertIn("несколько разных кодов", self.kinds_for("НФ-00000100 и НФ-00000101.7z"))
        self.assertIn("код набран латинской буквой H", self.kinds_for("HФ-00000105 Стол на кухню 1100х705х850.7z"))

    def test_out_of_scope_files(self):
        self.assertIn("вне области работы: изделие недействительно", self.kinds_for("НФ-00000102 Стол тёмный.7z"))
        self.assertIn("вне области работы: изделие не в «Товарах»", self.kinds_for("НФ-00000200 Работа сварщика.7z"))

    def test_name_format(self):
        self.assertIn("код не в начале имени файла", self.kinds_for("Стол на кухню (НФ-00000105).7z"))

    def test_group_name_with_slash_matches_by_punctuation_level(self):
        self.assertNotIn("файл не на своём месте", self.kinds_for("НФ-00000103 Кабель силовой.7z"))

    def test_duplicates_by_code(self):
        self.assertEqual(len(self.by_code["НФ-00000100"]), 3)    # три файла содержат код 100

    def test_find_codes(self):
        self.assertEqual(find_codes("a НФ-00001234 b НФ-00001234")[0][0], "НФ-00001234")
        self.assertEqual(len(find_codes("НФ-000012345")), 0)       # 9 цифр — не код
        self.assertEqual(find_codes("HФ-00001234")[0], ("НФ-00001234", "HФ-00001234"))
        # границы слева: УУНФ не распознаётся, скобка — распознаётся
        self.assertEqual(len(find_codes("УУНФ-00001234")), 0)

    def test_non_archive_and_long_path(self):
        # Отдельный временный архив с не-архивным файлом и слишком длинным путём.
        from kd_disk import scan_archive
        from kd_unf import read_unf as _r
        from kd_stage1 import build_scope as _s, group_metrics as _g
        from kd_names import visual_key
        root = build_archive()
        # не-архивный файл
        (root / "Лишняя папка" / "note.pdf").write_text("p")
        # файл с длинным путём
        deep = root / "Столы" / "Со светом"
        deep.mkdir(parents=True, exist_ok=True)
        long_name = "НФ-00000105 " + "д" * 240 + ".7z"
        (deep / long_name).write_text("x")
        scan = scan_archive(root)
        # не-архив помечен
        pdf = [f for f in scan.files if f.name == "note.pdf"][0]
        self.assertFalse(pdf.is_archive)
        # длинный путь детектируется через classify_files
        tree = _r(make_report(UNF))
        rc, scope = _s(tree)
        mm = _g(tree, scope)
        exp = build_expected(tree, scope, rc, mm)
        info, _c, _miss = analyze_folders(scan.folders, scan.files, exp)
        with patch("kd_match.long_paths_enabled", return_value=False):
            findings, _stats, _by = classify_files(scan.files, tree, scope, rc, exp, info, NameSuggester(scope), root=root)
            kinds = {fn.kind for fn in findings}
        self.assertIn("не архивное расширение", kinds)
        self.assertIn("полный путь слишком длинный", kinds)
        self.assertEqual(len(find_codes("XНФ-00001234")), 0)      # буква перед НФ
        self.assertEqual(find_codes("(НФ-00001234) Стол")[0][0], "НФ-00001234")


if __name__ == "__main__":
    unittest.main(verbosity=2)
