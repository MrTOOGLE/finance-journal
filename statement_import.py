"""Import the site's five-column CSV template, not bank-specific statements.

Duplicate candidates match date, integer cents, kind, normalized category key,
and normalized note exactly. Distinct operations can have identical fields;
we skip and report candidates but never alter or delete an existing operation.
"""

import csv
import io
import re
import unicodedata
from collections import Counter

from flask import abort, request
from werkzeug.exceptions import BadRequest


MAX_BODY_BYTES = 256 * 1024
MAX_DATA_LINES = 1200
PREVIEW_ROWS = 100
HEADERS = {'date;amount;kind;category;note': ';', 'date,amount,kind,category,note': ','}


def _read_csv():
    request.max_content_length = MAX_BODY_BYTES
    try:
        data = request.get_json()
    except RecursionError:
        abort(400, 'Слишком глубокая вложенность JSON.')
    if not isinstance(data, dict) or set(data) != {'csv'} or not isinstance(data['csv'], str):
        abort(400, 'Ожидался JSON с одним текстовым полем csv.')
    source = data['csv'].removeprefix('\ufeff')
    try:
        source.encode('utf-8')
    except UnicodeEncodeError:
        abort(400, 'CSV должен содержать корректный текст UTF-8.')
    with io.StringIO(source, newline='') as stream:
        delimiter = HEADERS.get(stream.readline().rstrip('\r\n'))
        if delimiter is None:
            abort(400, 'Ожидался заголовок date;amount;kind;category;note (или с запятыми).')
        start = stream.tell()
        for number, _ in enumerate(stream, 1):
            if number > MAX_DATA_LINES:
                abort(413, f'CSV может содержать не больше {MAX_DATA_LINES} строк данных.')
        stream.seek(start)
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        rows = []
        try:
            while True:
                line = reader.line_num + 2  # Physical start line, including the header.
                fields = next(reader, None)
                if fields is None:
                    break
                rows.append((line, fields))
        except csv.Error:
            abort(400, f'Некорректный формат CSV со строки {line}.')
    return rows


def _classify(line, fields, iso_date, category_name):
    row = dict(line=line, status='invalid', detail='', date='', category='', amount='')
    if len(fields) != 5:
        row['detail'] = 'Ожидалось ровно пять полей.'
        return row, None
    date, amount, kind, category, note = fields
    row.update(date=date[:64], category=category[:80], amount=amount[:64])
    if kind == 'transfer':
        row.update(status='transfer', detail='Перевод не импортируется.')
        return row, None
    try:
        if kind not in ('income', 'expense'):
            abort(400, 'Укажите тип: income, expense или transfer.')
        date = iso_date(date)
        category, name_key = category_name(category)

        if not re.fullmatch(r'[0-9]{1,10}(?:[.,][0-9]{1,2})?', amount):
            abort(400, 'Сумма должна содержать максимум 10 цифр до разделителя и 2 после.')
        whole, _, fraction = amount.replace(',', '.').partition('.')
        cents = int(whole) * 100 + int(fraction.ljust(2, '0'))
        if cents == 0:
            abort(400, 'Сумма должна быть больше нуля.')
        note = unicodedata.normalize('NFC', note.strip())
        if len(note) > 240 or any(unicodedata.category(char) in ('Cc', 'Cs') for char in note):
            abort(400, 'Недопустимый текст в поле «Комментарий».')
    except BadRequest as error:
        row['detail'] = error.description
        return row, None
    row.update(status='valid', detail='Готово к импорту.', date=date, category=category,
               amount=f'{cents // 100}.{cents % 100:02d}')
    return row, (cents, date, category, name_key, kind, note)


def _report(counts, rows, total):
    return {'summary': {'valid': counts['valid'], 'invalid': counts['invalid'],
                        'duplicates': counts['duplicate'], 'transfers': counts['transfer']},
            'rows': rows, 'total': total}


def register_import(app, db, iso_date, transaction_values, category_name):
    def run(commit):
        data = _read_csv()
        rows, counts = [], Counter()
        categories = {}
        seen = set()
        inserted = 0
        with db() as con:
            con.execute('BEGIN IMMEDIATE' if commit else 'BEGIN')
            for line, fields in data:
                row, values = _classify(line, fields, iso_date, category_name)
                if values is not None:
                    cents, date, name, key, kind, note = values
                    category_key = (kind, key)
                    if category_key not in categories:
                        match = con.execute('SELECT id FROM categories WHERE kind=? AND name_key=?', category_key).fetchone()
                        categories[category_key] = match[0] if match else None
                    category_id = categories[category_key]
                    # Совпадение полей означает возможный дубль.
                    fingerprint = (date, cents, category_key, note)
                    if fingerprint in seen or (category_id is not None and con.execute(
                        '''SELECT 1 FROM transactions
                           WHERE category_id=? AND kind=? AND spent_on=? AND cents=? AND note=? LIMIT 1''',
                        (category_id, kind, date, cents, note),
                    ).fetchone()):
                        row.update(status='duplicate', detail='Возможный точный дубликат; пропущен.')
                    elif commit:
                        if category_id is None:
                            category_id = con.execute('INSERT INTO categories(name,name_key,kind) VALUES (?,?,?)', (name, key, kind)).lastrowid
                            categories[category_key] = category_id
                        tx_values = transaction_values(con, dict(amount=row['amount'], date=date,
                                                                 category_id=category_id, kind=kind, note=note))
                        con.execute('INSERT INTO transactions(cents,spent_on,category_id,kind,note) VALUES (?,?,?,?,?)', tx_values)
                        inserted += 1
                    seen.add(fingerprint)
                counts[row['status']] += 1
                if len(rows) < PREVIEW_ROWS:
                    rows.append(row)
        result = _report(counts, rows, len(data))
        if commit:
            result['inserted'] = inserted
        return result

    @app.post('/api/import/preview')
    def import_preview():
        return run(commit=False)

    @app.post('/api/import/commit')
    def import_commit():
        return run(commit=True)
