import json
import os
import re
import sqlite3
import unicodedata
from datetime import date
from pathlib import Path

from flask import Flask, abort, g, jsonify, render_template, request, url_for
from werkzeug.exceptions import HTTPException
from auth import install_auth
from analytics_routes import register_analytics
from statement_import import register_import

KINDS = ('income', 'expense')
TX_FIELDS = {'amount', 'date', 'category_id', 'kind', 'note'}
TX_SELECT = '''SELECT t.id,t.cents,t.spent_on,t.category_id,t.kind,t.note,c.name AS category_name
FROM transactions t JOIN categories c ON c.id=t.category_id'''
TX_FILTER = ''' WHERE (? IS NULL OR t.kind=?) AND (? IS NULL OR t.category_id=?)
AND (? IS NULL OR t.spent_on>=?) AND (? IS NULL OR t.spent_on<=?) ORDER BY t.spent_on DESC,t.id DESC'''
SCHEMA = '''
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    name_key TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('income','expense')),
    UNIQUE(kind, name_key), UNIQUE(id, kind)
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, cents INTEGER NOT NULL CHECK(cents>0),
    spent_on TEXT NOT NULL, category_id INTEGER NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL,
    FOREIGN KEY(category_id,kind) REFERENCES categories(id,kind) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS transactions_date ON transactions(spent_on DESC,id DESC);
CREATE INDEX IF NOT EXISTS transactions_category ON transactions(category_id,kind);
'''


def create_app(database=None, *, auth=None):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config.update(MAX_CONTENT_LENGTH=16384,
                      TRUSTED_HOSTS=['localhost', '127.0.0.1'])
    db_path = Path(database or os.environ['FINANCE_DATABASE'])

    if database is None:
        auth = json.loads(Path(os.environ['FINANCE_AUTH_CONFIG']).read_text(encoding='utf-8'))
        if not isinstance(auth, dict):
            raise ValueError('Finance authentication configuration must be an object')
    if auth is not None:
        install_auth(app, auth)

    def db():
        if 'db' not in g:
            g.db = sqlite3.connect(db_path, timeout=5)
            g.db.row_factory = sqlite3.Row
            g.db.execute('PRAGMA foreign_keys=ON')
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        if connection := g.pop('db', None):
            connection.close()

    with app.app_context():
        db().executescript(SCHEMA)

    @app.before_request
    def check_request():
        if request.endpoint in ('login', 'logout'):
            return None  # HTML forms are checked by a session-bound CSRF token.
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if request.headers.get('X-Finance-Request') != '1' or request.headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
                abort(403, 'Изменения разрешены только через сайт или явно помеченный API-запрос.')
            origin = request.headers.get('Origin')
            if origin is not None and origin != request.host_url.rstrip('/'):
                abort(403, 'Запрос с другого сайта отклонён.')

    @app.after_request
    def protect(response):
        response.headers['Content-Security-Policy'] = "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'"
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        response.set_data(app.json.dumps({'error': error.description}))
        response.mimetype = 'application/json'
        return response

    @app.get('/')
    def index():
        return render_template('index.html')

    @app.get('/analytics')
    def analytics_page():
        return render_template('analytics.html')

    @app.get('/health')
    def health():
        db().execute('SELECT count(*) FROM categories').fetchone()
        return {'status': 'ok'}

    @app.route('/api/categories', methods=['GET', 'POST'])
    def categories():
        if request.method in ('GET', 'HEAD'):
            return jsonify([dict(row) for row in db().execute('SELECT id,name,kind FROM categories ORDER BY kind,name_key,id')])
        data = payload({'name', 'kind'}, {'name', 'kind'})
        name, key = category_name(data['name'])
        kind = valid_kind(data['kind'])
        try:
            with db() as con:
                ident = con.execute('INSERT INTO categories(name,name_key,kind) VALUES (?,?,?)', (name, key, kind)).lastrowid
                row = get_category(con, ident)
        except sqlite3.IntegrityError:
            abort(409, 'Категория с таким названием уже есть.')
        return dict(row), 201, {'Location': url_for('category', ident=ident)}

    @app.route('/api/categories/<int:ident>', methods=['GET', 'PATCH', 'DELETE'])
    def category(ident):
        con = db()
        if request.method in ('GET', 'HEAD'):
            return dict(get_category(con, ident))
        try:
            with con:
                con.execute('BEGIN IMMEDIATE')
                get_category(con, ident)
                if request.method == 'DELETE':
                    con.execute('DELETE FROM categories WHERE id=?', (ident,))
                    return '', 204
                data = payload({'name'}, {'name'})
                name, key = category_name(data['name'])
                con.execute('UPDATE categories SET name=?,name_key=? WHERE id=?', (name, key, ident))
                return dict(get_category(con, ident))
        except sqlite3.IntegrityError as exc:
            if request.method == 'DELETE':
                abort(409, 'Категория используется в операциях.')
            abort(409, 'Категория с таким названием уже есть.')

    @app.route('/api/transactions', methods=['GET', 'POST'])
    def transactions():
        con = db()
        if request.method in ('GET', 'HEAD'):
            params = filter_params(allow_page=True)
            page = query_number(request.args.get('page', '1'), 1000000)
            rows = con.execute(TX_SELECT + TX_FILTER + ' LIMIT 51 OFFSET ?', (*params, (page-1)*50)).fetchall()
            return jsonify([transaction_json(r) for r in rows[:50]]), 200, {'X-Has-More': '1' if len(rows) > 50 else '0'}
        data = payload(TX_FIELDS, TX_FIELDS - {'note'})
        data.setdefault('note', '')
        with con:
            con.execute('BEGIN IMMEDIATE')
            values = transaction_values(con, data)
            ident = con.execute('INSERT INTO transactions(cents,spent_on,category_id,kind,note) VALUES (?,?,?,?,?)', values).lastrowid
            result = get_transaction(con, ident)
        return result, 201, {'Location': url_for('transaction', ident=ident)}

    @app.route('/api/transactions/<int:ident>', methods=['GET', 'PATCH', 'DELETE'])
    def transaction(ident):
        con = db()
        if request.method in ('GET', 'HEAD'):
            return get_transaction(con, ident)
        with con:
            con.execute('BEGIN IMMEDIATE')
            current = get_transaction(con, ident)
            if request.method == 'DELETE':
                con.execute('DELETE FROM transactions WHERE id=?', (ident,))
                return '', 204
            current.update(payload(TX_FIELDS, set()))
            values = transaction_values(con, current)
            con.execute('UPDATE transactions SET cents=?,spent_on=?,category_id=?,kind=?,note=? WHERE id=?', (*values, ident))
            return get_transaction(con, ident)

    register_analytics(app, db, filter_params, iso_date, TX_SELECT, TX_FILTER)
    register_import(app, db, iso_date, transaction_values, category_name)
    return app


def filter_params(allow_page=False, allow_comparison=False):
    args = request.args
    allowed = {'kind', 'category_id', 'from', 'to'}
    if allow_page:
        allowed.add('page')
    if allow_comparison:
        allowed.update(('base', 'comparison'))
    if set(args) - allowed or any(len(v) != 1 for _, v in args.lists()):
        abort(400, 'Неизвестный или повторяющийся фильтр.')
    kind = valid_kind(args['kind']) if 'kind' in args else None
    cat = query_number(args['category_id']) if 'category_id' in args else None
    start = iso_date(args['from']) if 'from' in args else None
    end = iso_date(args['to']) if 'to' in args else None
    if start and end and start > end:
        abort(400, 'Начало периода позже конца.')
    return kind, kind, cat, cat, start, start, end, end


def valid_kind(value):
    if value not in KINDS:
        abort(400, 'Укажите тип: income или expense.')
    return value


def text(value, limit, field):
    if not isinstance(value, str):
        abort(400, f'Поле «{field}» должно быть текстом.')
    value = unicodedata.normalize('NFC', value.strip())
    if len(value) > limit or any(unicodedata.category(char) in ('Cc', 'Cs') for char in value):
        abort(400, f'Недопустимый текст в поле «{field}».')
    return value


def category_name(value):
    value = text(value, 80, 'Название')
    if not value:
        abort(400, 'Укажите название категории.')
    return value, value.casefold()


def payload(allowed, required):
    data = request.get_json()
    if not isinstance(data, dict) or set(data) - allowed or required - set(data) or not data:
        abort(400, 'Неверный набор полей JSON.')
    return data


def get_category(con, ident):
    if not 0 < ident <= 2**63 - 1:
        abort(404, 'Категория не найдена.')
    row = con.execute('SELECT id,name,kind FROM categories WHERE id=?', (ident,)).fetchone()
    if row is None:
        abort(404, 'Категория не найдена.')
    return row


def query_number(value, maximum=2**63 - 1):
    if not re.fullmatch(r'[1-9][0-9]{0,18}', value) or int(value) > maximum:
        abort(400, 'Ожидалось положительное целое число в допустимом диапазоне.')
    return int(value)


def iso_date(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    abort(400, 'Укажите корректную дату в формате YYYY-MM-DD.')


def transaction_values(con, data):
    amount = data['amount']
    if not isinstance(amount, str) or not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?', amount):
        abort(400, 'Сумма должна быть строкой, максимум 10 цифр до точки и 2 после.')
    whole, _, fraction = amount.partition('.')
    cents = int(whole)*100 + int(fraction.ljust(2, '0'))
    if cents == 0:
        abort(400, 'Сумма должна быть больше нуля.')
    kind = valid_kind(data['kind'])
    ident = data['category_id']
    if type(ident) is not int or not 0 < ident <= 2**53 - 1:
        abort(400, 'Укажите корректный ID категории.')
    if not con.execute('SELECT 1 FROM categories WHERE id=? AND kind=?', (ident, kind)).fetchone():
        abort(400, 'Категория не найдена или не подходит к типу операции.')
    return cents, iso_date(data['date']), ident, kind, text(data['note'], 240, 'Комментарий')


def transaction_json(row):
    result = dict(row)
    cents = result.pop('cents')
    result['amount'] = f'{cents//100}.{cents%100:02d}'
    result['date'] = result.pop('spent_on')
    return result


def get_transaction(con, ident):
    if 0 < ident <= 2**63 - 1:
        if row := con.execute(TX_SELECT + ' WHERE t.id=?', (ident,)).fetchone():
            return transaction_json(row)
    abort(404, 'Операция не найдена.')
