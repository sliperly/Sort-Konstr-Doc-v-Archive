"""
Сопоставление папок и файлов архива со структурой УНФ. Только чтение, диск не затрагивается.

Папки сопоставляются по уровням, сверху вниз: сегмент имени папки ищется среди
дочерних групп уже найденной родительской группы. Чем строже совпадение, тем лучше:
  0 — имя совпало полностью;
  1 — отличается регистром или пробелами;
  2 — отличается символами (ё/е, латиница вместо кириллицы, × вместо х);
  3 — отличаются знаки препинания или запрещённые символы (например, «/» и «,»).
Файлы привязываются к изделию только по коду НФ-XXXXXXXX. Артикул и название
используются лишь для подсказок по переименованию файлов без кода.
"""

import difflib
import os
import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from kd_names import diff_chars, has_unsafe_chars, loose_key, visual_key, win_key
from kd_unf import ERR, INFO, WARN
from kd_common import MAX_FILE_PATH, long_paths_enabled

ROOT = ""   # условный «родитель» верхних групп: сам корень архива
ROOT_LABEL = "(корень архива)"

# Код в имени файла. Допускается латинская H вместо кириллической Н: такой код находится,
# но помечается как ошибка набора с предложением исправления на Н.
# Граница слева: перед кодом не должно быть буквы или цифры (иначе «УУНФ-…», «XНФ-…» и т.п.).
# Скобка, пробел, подчёркивание перед НФ — допустимы (например, «(НФ-00036297)»).
CODE_IN_NAME = re.compile(r"(?<![0-9A-Za-zА-Яа-яЁё])[НH][ФΦ]-(\d{8})(?!\d)")

FOLDER_SUGGEST_CUTOFF = 0.75     # похожесть имён папок для подсказки «опечатка?»
FOLDER_SUGGEST_MAX_CANDIDATES = 5  # до скольких близких групп брать для листа «Предложения по папкам»
FILE_SUGGEST_MIN_RATIO = 0.5     # минимальная похожесть названия для подсказки по файлу без кода
FILE_SUGGEST_MAX_CANDIDATES = 1500
NOISE_WORDS = {"копия", "copy"}

KEYFUNCS = (lambda s: s, win_key, visual_key, loose_key)   # уровни совпадения 0..3

STATUS_OK = "совпадает"
STATUS_CASE = "отличается регистром или пробелами"
STATUS_CHARS = "отличается символами (ё/е, латиница/кириллица, ×/х)"
STATUS_PUNCT = "отличается знаками препинания или запрещёнными символами"
STATUS_NONE = "нет в структуре"
STATUS_AMBIG = "неоднозначно: одинаковые названия групп в УНФ"
STATUS_INSIDE = "внутри папки не из структуры"
LEVEL_STATUS = (STATUS_OK, STATUS_CASE, STATUS_CHARS, STATUS_PUNCT)


# ---------------------------------------------------------------------------
# Ожидаемая структура
# ---------------------------------------------------------------------------

@dataclass
class ExpGroup:
    code: str
    title: str
    parent: str          # код родительской группы или ROOT
    parts: tuple         # путь из названий групп от верхнего уровня
    direct: int          # действующих изделий прямо в группе
    total: int           # действующих изделий в группе и вложенных


class Expected:
    """Папки, которые должны быть в архиве по структуре УНФ (группа «Товары», только действующие изделия)."""

    def __init__(self):
        self.groups: dict = {}
        self.children = defaultdict(list)
        self._index: dict = {}
        self.leaf = defaultdict(list)        # loose_key(названия) -> [путь группы]

    def build_index(self) -> None:
        for parent, codes in self.children.items():
            idx = [defaultdict(list) for _ in KEYFUNCS]
            for code in codes:
                title = self.groups[code].title
                for level, fn in enumerate(KEYFUNCS):
                    idx[level][fn(title)].append(code)
            self._index[parent] = idx
        for g in self.groups.values():
            self.leaf[loose_key(g.title)].append("/".join(g.parts))

    def match_segment(self, parents, seg):
        """Ищет сегмент среди детей родителей. Возвращает (коды групп, уровень совпадения)."""
        for level, fn in enumerate(KEYFUNCS):
            key = fn(seg)
            if not key:
                continue
            found = []
            for p in parents:
                idx = self._index.get(p)
                if idx:
                    found.extend(idx[level].get(key, []))
            if found:
                return found, level
        return [], None


def build_expected(tree, scope, root_codes, metrics) -> Expected:
    exp = Expected()
    for code, (node, parts) in scope.items():
        if not node.is_group or code in root_codes:
            continue
        parent = ROOT if node.parent in root_codes else node.parent
        exp.groups[code] = ExpGroup(code, node.name.strip(), parent, tuple(parts),
                                    metrics["direct"][code], metrics["total"][code])
        exp.children[parent].append(code)
    exp.build_index()
    return exp


# ---------------------------------------------------------------------------
# Папки на диске
# ---------------------------------------------------------------------------

@dataclass
class FolderInfo:
    path: str
    status: str
    codes: list                  # коды найденных групп УНФ (несколько — если неоднозначно)
    level: int = None
    detail: str = ""
    suggestion: str = ""
    files_direct: int = 0
    files_total: int = 0
    dup_note: str = ""
    candidates: list = field(default_factory=list)   # [(имя группы, код, уверенность), ...] для выбора


def _fmt_paths(paths, limit=3) -> str:
    shown = " | ".join(paths[:limit])
    return shown + (" | ..." if len(paths) > limit else "")


def _suggest_folder(parents, seg, exp):
    """Для папки, которой нет в структуре: (подсказка, подробности)."""
    siblings = [c for p in parents for c in exp.children.get(p, [])]
    keys = {}
    for c in siblings:
        keys.setdefault(loose_key(exp.groups[c].title), c)
    close = difflib.get_close_matches(loose_key(seg), list(keys), n=1, cutoff=FOLDER_SUGGEST_CUTOFF)
    if close:
        title = exp.groups[keys[close[0]]].title
        ratio = difflib.SequenceMatcher(None, loose_key(seg), close[0]).ratio()
        return (f"возможно, переименовать в «{title}» ({ratio:.0%}): опечатка или старое название",
                "отличия: " + diff_chars(seg, title))
    same = exp.leaf.get(loose_key(seg), [])
    if same:
        return "", f"папка с таким именем в структуре находится здесь: {_fmt_paths(same)}"
    return "", ""


def suggest_folder_candidates(parents, seg, exp, cutoff=0.55, n=3):
    """До n близких по названию групп УНФ для переименования папки.

    Сначала ищем среди детей группы-родителя (наиболее вероятные), при нехватке —
    по всему дереву групп УНФ (например, папка попала в чужую категорию).
    Возвращает список кортежей (название_группы, код).
    """
    out = []
    seen = set()
    # 1) дети группы-родителя
    siblings = [c for p in parents for c in exp.children.get(p, [])]
    keys = {}
    for c in siblings:
        keys.setdefault(loose_key(exp.groups[c].title), c)
    close = difflib.get_close_matches(loose_key(seg), list(keys), n=n, cutoff=cutoff)
    for ck in close:
        code = keys[ck]
        title = exp.groups[code].title
        if code not in seen:
            seen.add(code)
            out.append((title, code))
    # 2) если не хватило — по всему дереву групп
    if len(out) < n:
        all_keys = {}
        for code, g in exp.groups.items():
            all_keys.setdefault(loose_key(g.title), code)
        close_all = difflib.get_close_matches(loose_key(seg), list(all_keys), n=n, cutoff=cutoff)
        for ck in close_all:
            code = all_keys[ck]
            if code in seen:
                continue
            seen.add(code)
            out.append((exp.groups[code].title, code))
            if len(out) >= n:
                break
    return out[:n]


def analyze_folders(folders, files, exp: Expected):
    """
    Сопоставляет папки диска со структурой.
    Возвращает ({путь: FolderInfo}, коллизии, ожидаемые-но-отсутствующие группы).
    """
    direct = Counter(f.folder for f in files)
    total = Counter(direct)
    ordered = sorted(folders, key=lambda p: (p.count("/"), p.casefold()))
    for path in sorted(folders, key=lambda p: p.count("/"), reverse=True):
        parent = path.rpartition("/")[0]
        if parent:
            total[parent] += total[path]

    result: dict = {}
    for path in ordered:
        parent_path, _, seg = path.rpartition("/")
        if parent_path == "":
            parents = [ROOT]
        else:
            pinfo = result.get(parent_path)
            if pinfo is None or not pinfo.codes:
                result[path] = FolderInfo(path, STATUS_INSIDE, [], None,
                                          files_direct=direct[path], files_total=total[path])
                continue
            parents = pinfo.codes

        codes, level = exp.match_segment(parents, seg)
        info = FolderInfo(path, STATUS_NONE, [], None, files_direct=direct[path], files_total=total[path])
        if not codes:
            info.suggestion, info.detail = _suggest_folder(parents, seg, exp)
            # до 3 кандидатов (имя, код, уверенность) для выбора на листе «Предложения по папкам»
            for title, code in suggest_folder_candidates(parents, seg, exp):
                info.candidates.append((title, code))
        elif len(set(codes)) > 1:
            info.status, info.codes, info.level = STATUS_AMBIG, list(dict.fromkeys(codes)), level
            info.detail = "группы УНФ: " + "; ".join(f"{c} «{'/'.join(exp.groups[c].parts)}»" for c in info.codes)
            info.suggestion = "сделать названия групп в УНФ различающимися"
        else:
            info.codes, info.level = [codes[0]], level
            info.status = LEVEL_STATUS[level]
            if level > 0:
                title = exp.groups[codes[0]].title
                info.detail = f"в структуре: «{title}»; отличия: " + diff_chars(seg, title)
                if has_unsafe_chars(title):
                    info.suggestion = ("название в УНФ содержит символы, недопустимые в имени папки; "
                                       "правило замены ещё не принято")
                else:
                    info.suggestion = f"переименовать в «{title}»"
        result[path] = info

    # Несколько папок диска на одну группу УНФ
    by_group = defaultdict(list)
    for info in result.values():
        if len(info.codes) == 1 and info.status in LEVEL_STATUS:
            by_group[(posixpath.dirname(info.path), info.codes[0])].append(info)
    collisions = []
    for infos in by_group.values():
        if len(infos) > 1:
            collisions.append(infos)
            for info in infos:
                others = [o.path.rpartition("/")[2] for o in infos if o is not info]
                info.dup_note = "несколько папок на одну группу УНФ; рядом: " + "; ".join(f"«{o}»" for o in others)

    matched = {c for info in result.values() for c in info.codes}
    missing = [g for code, g in exp.groups.items() if g.direct > 0 and code not in matched]
    return result, collisions, missing


# ---------------------------------------------------------------------------
# Подсказки по переименованию для файлов без кода
# ---------------------------------------------------------------------------

class NameSuggester:
    """Ищет в действующей номенклатуре позиции, похожие на имя файла без кода."""

    def __init__(self, scope):
        self.items = []
        self.index = defaultdict(set)
        for code, (node, parts) in scope.items():
            if node.is_group:
                continue
            tokens = loose_key(node.name).split()
            i = len(self.items)
            self.items.append((code, " ".join(tokens), "/".join(parts) or ROOT_LABEL, node.name.strip()))
            for t in set(tokens):
                if len(t) >= 2:
                    self.index[t].add(i)

    def suggest(self, stem: str) -> str:
        tokens = [t for t in loose_key(stem).split() if t not in NOISE_WORDS]
        nums = [t for t in tokens if any(c.isdigit() for c in t) and len(t) >= 2]
        words = [t for t in tokens if not any(c.isdigit() for c in t) and len(t) >= 4]

        known_nums = sorted((t for t in nums if t in self.index), key=lambda t: len(self.index[t]))
        if known_nums:
            cand = set(self.index[known_nums[0]])
            for t in known_nums[1:4]:
                cand &= self.index[t]
        else:
            known_words = sorted((t for t in words if t in self.index), key=lambda t: len(self.index[t]))
            if not known_words:
                return ""
            cand = set(self.index[known_words[0]])
            for t in known_words[1:3]:
                cand &= self.index[t]
        if not cand or len(cand) > FILE_SUGGEST_MAX_CANDIDATES:
            return ""

        joined = " ".join(tokens)
        scored = sorted(((difflib.SequenceMatcher(None, joined, self.items[i][1]).ratio(), i) for i in cand),
                        reverse=True)
        top = [(r, i) for r, i in scored[:3] if r >= FILE_SUGGEST_MIN_RATIO]
        return "; ".join(f"{self.items[i][0]} «{self.items[i][3][:70]}» ({r:.0%}) → {self.items[i][2]}"
                         for r, i in top)


# ---------------------------------------------------------------------------
# Файлы на диске
# ---------------------------------------------------------------------------

@dataclass
class FileFinding:
    kind: str
    severity: str
    file: object
    codes: tuple = ()
    expected_folder: str = ""
    folder_status: str = ""
    detail: str = ""
    suggestion: str = ""


def archive_namelist(path: str):
    """Список путей внутри архива (.7z/.rar/.zip) БЕЗ распаковки. None — не удалось прочитать."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".7z":
            import py7zr
            with py7zr.SevenZipFile(path, "r") as z:
                return z.getnames()
        if ext == ".rar":
            import rarfile
            with rarfile.RarFile(path) as z:
                return z.namelist()
        if ext == ".zip":
            import zipfile
            with zipfile.ZipFile(path) as z:
                return z.namelist()
    except Exception:
        return None
    return None


def article_from_basename(basename: str) -> str:
    """Артикул (чертёжное обозначение) из имени файла/папки внутри архива.
    Первый токен до пробела. Артикул оканчивается на `.XX.XX.XXX` (например
    `НТИП-664.00.00.000`, `ЗВП-1.6х0.9х0.3-01.00.000`), разделителем может быть
    точка или дефис. Возвращает весь токен-артикул или пустую строку. Без ведущих !/X."""
    import os as _os
    stem = _os.path.splitext(basename)[0]
    def _valid(t):
        # артикул заканчивается номером счёта: <цифры>.<две цифры>.<три цифры> (01.00.000)
        # или сокращённым <цифры>.<три цифры> (00.000 у деталей/сборок RST и др.)
        return bool(t and (re.search(r"(?:\.|-)\d+\.\d\d\.\d\d\d$", t) or
                           re.search(r"(?:\.|-)\d+\.\d{3}$", t)))
    # Штатный разделитель «артикул _ наименование» и артикул-подчёркивание в имени чертежа.
    # Сначала пробуем токен до пробела (как раньше); если он не похож на артикул —
    # отрезаем по подчёркиванию (артикул нередко склеен с названием через `_` без пробела,
    # пример: `ПРТсв-0.6х0.4х0.02-01.00.000_Противень…`).
    token = re.split(r"\s", stem, maxsplit=1)[0]
    if not _valid(token):
        token = re.split(r"_", stem, maxsplit=1)[0]
    if not _valid(token):
        return ""
    return token.lstrip("!XxХх")


def find_code_by_article_in_tree(name: str, tree) -> str:
    """Ищет код НФ-XXXXXXXX по артикулу в дереве УНФ. Артикул извлекается из оглавления
    архива (передаём уже готовый артикул как `name`). Совпадение по префиксу (мин. 5 символов),
    неоднозначность -> пустая строка."""
    import re as _re
    art = (name or "").strip()
    if not art:
        return ""
    def norm(s):
        return _re.sub(r"[^a-zа-я0-9]", "", s.lower().replace("х", "x").replace("Х", "x"))
    target = norm(art)
    if len(target) < 5:
        return ""
    def is_retired_node(node):
        # Узел, выведенный из обращения: имя начинается с `!` и/или `X`/`x` (кириллица/латиница,
        # любой регистр). Такие дубли-коды одного артикула (напр. «Стол упаковки … КО» и
        # «Х Стол упаковки … КО») не должны создавать неоднозначность при поиске по артикулу.
        nm = (getattr(node, "name", "") or "").lstrip()
        i = 0
        while i < len(nm) and nm[i] in "!XxХх":
            i += 1
        return i > 0

    matches = []
    for node in tree.nodes.values():
        if getattr(node, "is_group", True) or not getattr(node, "article", ""):
            continue
        if is_retired_node(node):
            continue
        nn = norm(node.article)
        if len(nn) >= 5 and (nn.startswith(target) or target.startswith(nn)):
            matches.append(node.code)
    matches = list(dict.fromkeys(matches))
    return matches[0] if len(matches) == 1 else ""


def detect_code_inside_archive(file, root, tree) -> str:
    """Пытается найти код НФ-XXXXXXXX или артикул внутри архива файла без кода в имени.
    Возвращает код (если сошёлся с УНФ) или пустую строку. root — корень архива, tree — дерево УНФ."""
    import os as _os
    # Путь строим через Path (а не os.path.join), чтобы корректно обрабатывать `file.folder`
    # с разделителем «/» на Windows. os.path.join смешивает «\» и «/» и даёт неверный путь,
    # из-за чего архив не открывался и распознавание «без кода» по артикулу не срабатывало.
    from pathlib import Path as _Path
    p = str(_Path(str(root)) / (file.folder or "") / file.name)
    lst = archive_namelist(p)
    if not lst:
        return ""
    nf_codes = []
    arts = set()
    for entry in lst:
        base = _os.path.basename(str(entry))
        # Временные lock-файлы (~$…, обычно от Word/Excel) артикулом чертёжа не являются;
        # их наличие (напр. ~$ПНС2У-…-00.000) иначе создаёт ложный «второй главный артикул»
        # и мешает однозначному распознаванию. Пропускаем такие записи.
        if base.startswith("~$"):
            continue
        a = article_from_basename(base)
        if a:
            arts.add(a)
        m = re.search(r"НФ-\d{8}", str(entry))
        if m:
            nf_codes.append(m.group(0))
    # Прямой код НФ в оглавлении — приоритет (уже код, не артикул).
    if nf_codes:
        return nf_codes[0]
    # По каждому найденному артикулу ищем действующий код в УНФ (retired-узлы исключаются).
    # Изделие распознаём только если ВСЕ артикулы архива дают один и тот же единственный код:
    #   - в архиве один артикул (стол упаковки, ванна) -> это изделие;
    #   - в архиве несколько артикулов (изделие + подсборки/детали) -> все должны вести
    #     к одному коду, чтобы распознавание оставалось однозначным.
    # Это заменяет прежнее отсечение «главного артикула по 00.000$»: подсборки вида
    # «-01.00.000» у одних изделий тоже являются чертежом изделия (СТУ-КО-…-01.00.000),
    # так что regex-фильтр был ненадёжен — важна связка артикул <-> код в УНФ.
    codes = set()
    for a in arts:
        c = find_code_by_article_in_tree(a, tree)
        if c:
            codes.add(c)
    if len(codes) == 1:
        return codes.pop()
    return ""


def find_codes(name: str):
    """Коды НФ в имени файла: [(канонический код, как написано в имени)], без повторов."""
    seen, out = set(), []
    for m in CODE_IN_NAME.finditer(name):
        code = "НФ-" + m.group(1)
        if code not in seen:
            seen.add(code)
            out.append((code, m.group(0)))
    return out


def _path_of(parts) -> str:
    return "/".join(parts) if parts else ROOT_LABEL


def classify_files(files, tree, scope, root_codes, exp, folder_info, suggester=None, root=None):
    """
    Проверяет каждый файл. Возвращает (находки, статистика, {код: [файлы]}).
    Изделие определяется только по коду НФ. root — корень архива (str/Path), нужен для
    оценки длины полного пути файла.
    """
    findings: list = []
    stats = Counter()
    by_code = defaultdict(list)
    detected_files = defaultdict(list)   # код артикула -> список распознанных DiskFile
    root_len = len(str(root)) if root else 0

    for f in files:
        stats["файлов"] += 1
        # Не-архивный файл (не .rar/.zip/.7z): в архиве такого быть не должно.
        # Показываем в отчёте; на этапе 3 он не переносится как архив и не считается
        # вторым действующим архивом изделия (ТЗ 6.1).
        if getattr(f, "is_archive", True) is False:
            stats["не архив"] += 1
            findings.append(FileFinding(
                "не архивное расширение", WARN, f, (), "",
                (folder_info.get(f.folder).status if f.folder and folder_info.get(f.folder) else ""),
                f"файл не является архивом (.rar/.zip/.7z); в архиве КД таких файлов быть не должно",
                "проверить файл вручную (не переносится как архив)"))
        found = find_codes(f.name)
        finfo = folder_info.get(f.folder) if f.folder else None
        folder_status = finfo.status if finfo else ("корень архива" if not f.folder else "")

        # Длина полного пути файла (корень + подпапка + имя) — МЕХАНИЗМ ОТКЛЮЧЁН.
        # Классический предел 260/259 больше не применяется: в системе включён режим
        # длинных путей (LongPathsEnabled=1), и длина пути не ограничивает создание
        # структуры папок по УНФ. Статус «полный путь слишком длинный» не выдаём.
        # (Исторический блок вычисления пути и предупреждение убраны — см. git.)

        for canonical, raw in found:
            by_code[canonical].append(f)
            if raw != canonical:
                findings.append(FileFinding(
                    "код набран латинской буквой H", ERR, f, (canonical,), "", folder_status,
                    f"в имени «{raw}», нужно «{canonical}»; отличия: " + diff_chars(raw, canonical),
                    f"исправить имя на «{f.name.replace(raw, canonical)}»"))

        # --- нет кода ---
        if not found:
            stats["без кода"] += 1
            stem = os.path.splitext(f.name)[0]
            hint = suggester.suggest(stem) if suggester else ""
            # признак вывода из обращения — не угадываем код, файл идёт в ручной разбор
            detected = ""
            if getattr(f, "is_archive", True) and root is not None:
                detected = detect_code_inside_archive(f, root, tree)
            if detected:
                # артикул/код найден ВНУТРИ архива. Дорожку выбираем по числу экземпляров кода:
                # уникальный код -> переименовать на месте; код в нескольких экземплярах -> дубль.
                # Сюда добавляем в by_code (чтобы дубли ловились в «Дубли по коду»), а пометку
                # для листа «Файлы» выставим на втором проходе по завершении classify_files.
                detected_files[detected].append(f)
                findings.append(FileFinding(
                    "распознан по артикулу внутри архива", WARN, f, (detected,), "", folder_status,
                    f"код не в имени файла; распознан внутри архива по артикулу: {detected}",
                    ""))
                continue
            findings.append(FileFinding(
                "нет кода НФ", WARN, f, (), "", folder_status,
                "по имени файла изделие не определить; файл не переносится",
                ("кандидаты: " + hint) if hint else "подходящих позиций в действующей номенклатуре не найдено"))
            continue

        # --- несколько разных кодов ---
        if len(found) > 1:
            stats["несколько кодов"] += 1
            parts = []
            for code, _raw in found:
                node = tree.nodes.get(code)
                if node is None:
                    parts.append(f"{code}: нет в УНФ")
                elif code in scope:
                    parts.append(f"{code}: {_path_of(scope[code][1])}")
                else:
                    parts.append(f"{code}: вне области работы")
            findings.append(FileFinding(
                "несколько разных кодов", WARN, f, tuple(c for c, _ in found), "", folder_status,
                "; ".join(parts), "оставить один код или разделить файл по изделиям"))
            continue

        # --- ровно один код ---
        code = found[0][0]
        node = tree.nodes.get(code)
        if node is None:
            stats["код не найден в УНФ"] += 1
            findings.append(FileFinding("код не найден в УНФ", ERR, f, (code,), "", folder_status,
                                        "такого кода нет в выгрузке: опечатка или позиция удалена",
                                        "проверить код"))
            continue
        if node.is_group:
            stats["код группы"] += 1
            findings.append(FileFinding("код принадлежит группе, а не изделию", ERR, f, (code,), "", folder_status,
                                        f"{code} — группа «{node.name.strip()}»", "проверить код"))
            continue
        if node.invalid:
            stats["вне области: недействительно"] += 1
            findings.append(FileFinding("вне области работы: изделие недействительно", INFO, f, (code,), "",
                                        folder_status, f"«{node.name.strip()}» помечено «Недействительна»", ""))
            continue
        if code not in scope:
            stats["вне области: не «Товары»"] += 1
            findings.append(FileFinding("вне области работы: изделие не в «Товарах»", INFO, f, (code,), "",
                                        folder_status, f"«{node.name.strip()}» не относится к группе «Товары»", ""))
            continue

        # действующее изделие в «Товарах»: проверяем место и формат имени
        expected_folder = _path_of(scope[code][1])
        want = ROOT if node.parent in root_codes else node.parent
        current = [ROOT] if not f.folder else (finfo.codes if finfo else [])
        if want in current:
            stats["на своём месте"] += 1
        else:
            stats["не на своём месте"] += 1
            if not f.folder:
                where = "лежит в корне архива"
            elif finfo and finfo.codes:
                where = "лежит в группе «" + "/".join(exp.groups[finfo.codes[0]].parts) + "»"
            else:
                where = "лежит в папке, которой нет в структуре"
            findings.append(FileFinding("файл не на своём месте", WARN, f, (code,), expected_folder, folder_status,
                                        where, f"перенести в «{expected_folder}»"))

        stem, ext = os.path.splitext(f.name)
        expected_stem = f"{code} {node.name.strip()}"
        if visual_key(stem) != visual_key(expected_stem):
            stats["имя не по формату"] += 1
            starts = visual_key(stem).startswith(visual_key(code))
            kind = "название в имени файла отличается от УНФ" if starts else "код не в начале имени файла"
            suggestion = expected_stem + ext
            if has_unsafe_chars(expected_stem):
                suggestion += " (в названии из УНФ есть недопустимые символы; правило замены не принято)"
            findings.append(FileFinding(kind, INFO, f, (code,), expected_folder, folder_status,
                                        "формат имени: «НФ-XXXXXXXX Название из УНФ»", suggestion))
    # Второй проход: для файлов, распознанных по артикулу внутри архива, выбираем дорожку
    # по числу экземпляров кода. Уникальный код -> переименовать на месте; код в нескольких
    # экземплярах (дубли одного изделия, код уникален) -> дубль, в «Дубли по коду» (исключается).
    for fd in findings:
        if fd.kind != "распознан по артикулу внутри архива" or not fd.codes:
            continue
        code = fd.codes[0]
        total = len(detected_files.get(code, [])) + len(by_code.get(code, []))
        by_code[code].append(fd.file)
        if total <= 1:
            # единственный экземпляр изделия — переименовываем на месте
            fd.kind = "переименовать по артикулу, найденному внутри архива"
            fd.suggestion = f"переименовать на месте в «{code} ...» по УНФ"
        else:
            # несколько экземпляров одного кода (дубль) — уходит в «Дубли по коду» -> в исключённую
            fd.kind = "дубль по артикулу, найденному внутри архива"
            fd.suggestion = "несколько экземпляров одного изделия; дубль убирается в исключённую"
    return findings, stats, by_code
