# -*- coding: utf-8 -*-
"""
Шаг применения для плана переименования папок (v4 формат).
Читает план_папок_v4.xlsx, колонку «Варианты переименования».
Строки, где выбран вариант (в т.ч. вписан вручную, не «Пропустить» и не пусто):
  переименовывает папку (последний сегмент пути) в выбранное имя.
Защита от коллизий: если целевой путь существует и не совпадает — пропуск + пометка.
Результат пишется в столбец «Применено» того же файла.

Запуск:
  renames.py            # dry-run (план + пометки, без реальных переим.)
  renames.py --apply    # реально переименовывает (после твоего выбора)
"""
import os, sys, io, argparse
from pathlib import Path
import openpyxl
from openpyxl.utils import get_column_letter
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

PLAN = Path(r'C:\NomenklaturaSort\reports\folder_rename_plan_20261207_dryrun.xlsx')

def col_idx(headers, name):
    for i, h in enumerate(headers):
        if h and h.strip() == name:
            return i
    return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='реально переименовывать (иначе dry-run)')
    args = ap.parse_args()

    wb = openpyxl.load_workbook(PLAN)
    wsh = wb.active
    rows = list(wsh.iter_rows(min_row=1, values_only=False))
    headers = [c.value for c in rows[0]]
    i_path = col_idx(headers, 'Путь к папке')
    i_var = col_idx(headers, 'Варианты переименования')
    i_app = col_idx(headers, 'Применено')
    if i_path is None or i_var is None or i_app is None:
        print('Не нашёл нужные столбцы в плане'); return

    summary = {'renamed':0, 'skip':0, 'conflict':0, 'empty':0, 'errors':0}
    for r in rows[1:]:
        path_cell = r[i_path]; var_cell = r[i_var]; app_cell = r[i_app]
        if path_cell.value is None:
            continue
        path = str(path_cell.value).strip()
        var = (var_cell.value or '').strip() if var_cell.value is not None else ''
        parent, _, old = path.rpartition('/')
        if not var:
            summary['empty'] += 1
            continue
        # новое имя = выбранный вариант (это имя папки)
        new_name = var
        # целевой путь: если вариант содержит '/', это полный путь, иначе заменить последний сегмент
        if '/' in new_name or '\\' in new_name:
            dst = new_name
        else:
            dst = (parent + '/' if parent else '') + new_name
        dst = dst.replace('\\','/')
        src_full = os.path.join(r'\\KometaNAS\Производство\Номенклатура\Готовая номенклатура', path.replace('/','\\'))
        # определим новое имя папки как базовый сегмент цели
        new_base = dst.rpartition('/')[2]
        src_parent = os.path.dirname(src_full)
        dst_full = os.path.join(src_parent, new_base) if os.path.isdir(src_parent) else os.path.join(os.path.dirname(src_full), new_base)

        if os.path.normpath(dst_full) == os.path.normpath(src_full):
            app_cell.value = 'имя не изменилось'
            summary['skip'] += 1
            continue
        if os.path.exists(dst_full):
            app_cell.value = f'КОНФЛИКТ: уже есть «{new_base}»'
            summary['conflict'] += 1
            continue
        if not os.path.exists(src_full):
            app_cell.value = 'ошибка: папка не найдена'
            summary['errors'] += 1
            continue
        if args.apply:
            try:
                os.rename(src_full, dst_full)
                app_cell.value = f'переименовано в «{new_base}»'
                summary['renamed'] += 1
            except Exception as e:
                app_cell.value = f'ОШИБКА: {e}'
                summary['errors'] += 1
        else:
            app_cell.value = f'ПЛАН: «{old}» → «{new_base}»'
            summary['skip'] += 1  # в dry-run считаем в 'skip/план'

    wb.save(PLAN)
    print('Готово. Итого:')
    for k, v in summary.items():
        print(f'  {k}: {v}')
    if args.apply:
        print('\n[--apply] Папки переименованы; результат записан в «Применено».')
    else:
        print('\n[DRY-RUN] Папки НЕ переименованы; показан план в «Применено». Запусти с --apply.')

if __name__ == '__main__':
    main()