"""Create a fresh SQLite analytics demo: February 2025–November 2026, all fictional.

Compare October and November 2026: more and costlier café visits, fewer trips,
and a one-off 62,490 ₽ refrigerator replacement on 2026-11-18 (Дом и быт).
Run explicitly; the regular app factory does not seed transactions.
"""

import argparse
import csv
import os
import random
import sqlite3
from calendar import monthrange
from contextlib import ExitStack, closing
from pathlib import Path

from app import create_app



UNUSUAL_PAYMENT = ('2026-11-18', 6_249_000, 'expense', 'Дом и быт',
                   'Разовая замена сломанного холодильника (демо)')
INSTANCE_DATABASE = Path(__file__).resolve().parent / 'instance' / 'finance.sqlite3'
SQLITE_SIDECARS = ('-journal', '-wal', '-shm')


def demo_rows():
    rng = random.Random(202611)
    rows = []
    for offset in range(22):
        year, month = divmod(2025 * 12 + 1 + offset, 12)
        month += 1
        last_day = monthrange(year, month)[1]
        prefix = f'{year}-{month:02}'
        november_demo = prefix == '2026-11'

        def add(day, rubles, category, note, *, kind='expense', kopecks=0):
            rows.append((f'{prefix}-{day:02}', rubles * 100 + kopecks, kind, category, note))

        def visits(count, category, low, high, notes):
            for day in sorted(rng.sample(range(1, last_day + 1), count)):
                add(day, rng.randint(low, high), category, rng.choice(notes),
                    kopecks=rng.choice((0, 0, 0, 50, 90, 99)))

        salary = 93_000 if year == 2025 else 99_000
        add(7, salary * 3 // 5, 'Зарплата', 'Основная выплата', kind='income')
        add(22, salary * 2 // 5, 'Зарплата', 'Аванс', kind='income')
        add(last_day, rng.randint(480, 1_020), 'Проценты', 'Проценты по накоплениям',
            kind='income', kopecks=rng.randint(0, 99))
        if offset % 4 != 2:
            add(rng.randint(11, 27), rng.randint(3_200, 8_100), 'Подработка',
                rng.choice(('Консультация', 'Разовая настройка сайта')), kind='income')

        add(5, 28_000 if year == 2025 else 30_000, 'Жильё', 'Аренда квартиры')
        utilities = rng.randint(3_400, 4_300) + (1_500 if month in (11, 12, 1, 2, 3) else 0)
        add(15, utilities, 'Жильё', 'Коммунальные услуги')
        add(8, 650, 'Связь', 'Мобильный тариф')
        add(20, 800, 'Связь', 'Домашний интернет')
        visits(rng.randint(11, 14), 'Продукты', 570, 2_650,
               ('Покупки на неделю', 'Овощи и фрукты', 'Продукты к завтракам'))
        visits(6 if november_demo else rng.randint(10, 13), 'Транспорт', 85, 460,
               ('Поездка по городу', 'Транспортная карта', 'Поездка в выходной'))
        visits(15 if november_demo else rng.randint(6, 8), 'Кафе',
               650 if november_demo else 240, 1_240 if november_demo else 790,
               ('Кофе и выпечка', 'Обед в кафе', 'Встреча за кофе'))
        visits(rng.randint(7, 9), 'Дом и быт', 270, 2_550,
               ('Хозяйственные товары', 'Средства для уборки', 'Мелочи для дома'))
        visits(rng.randint(2, 3), 'Здоровье', 260, 1_950,
               ('Покупка в аптеке', 'Расходы на здоровье'))
        visits(rng.randint(2, 4), 'Досуг', 420, 2_100,
               ('Билет в кино', 'Книга', 'Билет на выставку'))
        if november_demo:
            rows.append(UNUSUAL_PAYMENT)
    return sorted(rows, key=lambda row: row[0])


def _output_path(path):

    path = Path(path)
    path = path.parent.resolve() / path.name
    main_paths = [INSTANCE_DATABASE]
    if configured := os.environ.get('FINANCE_DATABASE'):
        main_paths.append(Path(configured))
    for main in main_paths:
        for base in (main.parent.resolve() / main.name, main.resolve()):
            if path in {base, *(base.with_name(base.name + suffix) for suffix in SQLITE_SIDECARS)}:
                raise ValueError(f'Отказ: путь относится к основной базе: {path}')
    return path


def _populate_database(path):
    create_app(path)
    rows = demo_rows()
    categories = sorted({(name, kind) for _, _, kind, name, _ in rows})
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=5)) as con, con:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        if con.execute('SELECT EXISTS(SELECT 1 FROM categories) OR '
                       'EXISTS(SELECT 1 FROM transactions)').fetchone()[0]:
            raise ValueError('Новая база должна быть пуста.')
        ids = {(name, kind): con.execute(
            'INSERT INTO categories(name,name_key,kind) VALUES (?,?,?)',
            (name, name.casefold(), kind)).lastrowid for name, kind in categories}
        con.executemany('INSERT INTO transactions(cents,spent_on,category_id,kind,note) VALUES (?,?,?,?,?)',
                        ((cents, day, ids[name, kind], kind, note)
                         for day, cents, kind, name, note in rows))
    return len(categories), len(rows)


def _write_example_csv(stream):
    day, cents, kind, category, note = UNUSUAL_PAYMENT
    writer = csv.writer(stream, delimiter=';', lineterminator='\n')
    writer.writerows((
        ('date', 'amount', 'kind', 'category', 'note'),
        ('2026-11-30', '365.50', 'expense', 'Кафе', 'Кофе с собой из демо-выписки'),
        ('2026-11-29', '5000.00', 'transfer', 'Переводы', 'Перевод между своими счетами (демо)'),
        ('2026-11-31', '245.00', 'expense', 'Продукты', 'Несуществующая дата (демо)'),
        (day, f'{cents // 100}.{cents % 100:02}', kind, category, note),
    ))


def seed(path, *, example_csv=None):
    """Exclusively create the demo outputs, returning (categories, transactions)."""
    path = _output_path(path)
    sidecars = {path.with_name(path.name + suffix) for suffix in SQLITE_SIDECARS}
    for sidecar in sorted(sidecars):
        if os.path.lexists(sidecar):
            raise FileExistsError(f'Отказ: рядом уже есть файл SQLite: {sidecar}')
    example = _output_path(example_csv) if example_csv is not None else None
    if example in {path, *sidecars}:
        raise ValueError('Укажите отдельный выходной путь для CSV.')

    # При ошибке удаляем только файлы, созданные этим запуском.
    with ExitStack() as rollback:
        with path.open('xb'):
            rollback.callback(path.unlink, missing_ok=True)
        if example is not None:
            with example.open('x', encoding='utf-8', newline='') as stream:
                rollback.callback(example.unlink, missing_ok=True)
                _write_example_csv(stream)
        counts = _populate_database(path)
        rollback.pop_all()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='New SQLite file (must not exist)')
    parser.add_argument('--example-csv', type=Path, help='Optional new UTF-8 sample CSV (must not exist)')
    args = parser.parse_args()
    try:
        categories, transactions = seed(args.database, example_csv=args.example_csv)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f'{exc}\n')
    print(f'Категории: {categories}; операции: {transactions}. База: {args.database}')
    if args.example_csv is not None:
        print(f'Пример CSV: {args.example_csv}')


if __name__ == '__main__':
    main()
