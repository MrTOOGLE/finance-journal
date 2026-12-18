import argparse
import csv
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from analytics import analyze
from app import category_name, create_app, iso_date, transaction_values
from app import create_app
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from flask import g
from pathlib import Path
from report import workbook
from statement_import import register_import
from threading import Barrier
from unittest.mock import patch
from werkzeug.security import generate_password_hash
from xml.etree import ElementTree
from xml.etree import ElementTree as ET
from zipfile import ZipFile


class OccupiedDatabase(ValueError):
    pass


CATEGORIES = (
    ('Зарплата', 'income'), ('Подработка', 'income'), ('Проценты', 'income'),
    ('Жильё', 'expense'), ('Продукты', 'expense'), ('Транспорт', 'expense'),
    ('Кафе', 'expense'), ('Связь', 'expense'),
)


def demo_rows():
    extras = (
        (1, 21, 420000, 'Оплата небольшого проекта'),
        (6, 12, 118000, 'Обед в кафе'),
        (7, 9, 65000, 'Мобильный интернет'),
        (2, 28, 84520, 'Проценты по накоплениям'),
    )
    for month in range(1, 12):
        entries = (
            (0, 7, 7400000 + (month % 3)*125000, 'Первая выплата за месяц'),
            (3, 10, 2480000 + (month >= 8)*75000, 'Аренда'),
            (4, 14, 413720 + month*9630, 'Покупки на неделю'),
            (5, 23, 80900 + (month % 4)*20750, 'Поездки за неделю'),
            extras[(month - 1) % len(extras)],
        )
        for category, day, cents, note in entries:
            yield category, f'2026-{month:02}-{day:02}', cents, note
    yield 1, '2026-12-01', 580000, 'Оплата консультации'
    yield 4, '2026-12-02', 328450, 'Покупки на неделю'


def seed(path):
    target = Path(path).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(target, uri=True, timeout=5)) as con, con:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        if con.execute('SELECT EXISTS(SELECT 1 FROM categories) OR EXISTS(SELECT 1 FROM transactions)').fetchone()[0]:
            raise OccupiedDatabase('База не пуста: ничего не изменено.')
        ids = [con.execute('INSERT INTO categories(name,name_key,kind) VALUES (?,?,?)', (name, name.casefold(), kind)).lastrowid
               for name, kind in CATEGORIES]
        entries = [(cents, day, ids[cat], CATEGORIES[cat][1], note) for cat, day, cents, note in demo_rows()]
        con.executemany('INSERT INTO transactions(cents,spent_on,category_id,kind,note) VALUES (?,?,?,?,?)', entries)
    return len(ids), len(entries)


def extra_demo_rows():
    samples = (
        (4, 2, 134650, 'Продукты к завтракам'),
        (5, 3, 38000, 'Проезд и пересадки'),
        (6, 5, 76500, 'Кофе и выпечка'),
        (7, 8, 54000, 'Тариф связи'),
        (4, 11, 219570, 'Овощи и продукты'),
        (3, 15, 351420, 'Коммунальные услуги'),
        (2, 17, 25350, 'Проценты на остаток'),
        (5, 20, 63000, 'Поездка в выходной'),
        (6, 25, 129000, 'Ужин с друзьями'),
        (1, 27, 375000, 'Оплата консультации'),
    )
    for month in range(1, 12):
        for category, day, cents, note in samples:
            if category == 3 and month in (4, 9):
                cents, note = 6189000, 'Разовый ремонт квартиры'
            yield category, f'2026-{month:02}-{day:02}', cents + (month % 5)*1370, note
    yield 7, '2026-11-30', 62000, 'Дополнительный пакет связи'
    yield 5, '2026-12-03', 48000, 'Поездка по городу'


def append_demo(path):
    target = Path(path).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(target, uri=True, timeout=5)) as con, con:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        lookup = {(name, kind): ident for ident, name, kind in con.execute('SELECT id,name,kind FROM categories')}
        if not set(CATEGORIES) <= lookup.keys():
            raise OccupiedDatabase('Демо-категории отсутствуют или переименованы: ничего не изменено.')
        inserted = 0
        for cat, day, cents, note in extra_demo_rows():
            values = (cents, day, lookup[CATEGORIES[cat]], CATEGORIES[cat][1], note)
            inserted += con.execute('''INSERT INTO transactions(cents,spent_on,category_id,kind,note)
                SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM transactions
                    WHERE cents=? AND spent_on=? AND category_id=? AND kind=? AND note=?)''',
                (*values, *values)).rowcount
    return inserted


class ApiTest(unittest.TestCase):
    def setUp(self):
        from app import create_app
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.sqlite3'
        self.client = create_app(self.path).test_client()

    def send(self, method, url, data=None, origin='http://localhost'):
        return self.client.open(url, method=method, data=json.dumps(data) if data is not None else None,
                                content_type='application/json' if data is not None else None,
                                headers={'Origin': origin, 'X-Finance-Request': '1'})

    def test_category_lifecycle(self):
        url = '/api/categories'
        self.assertEqual(self.client.get(url).json, [])
        response = self.send('POST', url, {'name': 'Еда', 'kind': 'expense'})
        self.assertEqual(response.status_code, 201)
        detail = response.headers['Location']
        self.assertEqual(self.send('PATCH', detail, {'name': 'Продукты'}).json['name'], 'Продукты')
        self.assertEqual(self.client.get(detail).json['name'], 'Продукты')
        self.assertEqual(self.client.head(detail).status_code, 200)
        self.assertEqual(self.send('DELETE', detail).status_code, 204)
        self.assertEqual(self.client.get(detail).status_code, 404)

    def test_reject_duplicate_invalid_and_cross_origin(self):
        url = '/api/categories'
        data = {'name': 'Такси', 'kind': 'expense'}
        self.assertEqual(self.client.post(url, json=data).status_code, 403)
        self.assertEqual(self.send('POST', url, data, 'https://other.invalid').status_code, 403)
        self.assertEqual(self.send('POST', url, {**data, 'name': '\ud800'}).status_code, 400)
        self.assertEqual(self.send('POST', url, data).status_code, 201)
        self.assertEqual(self.send('POST', url, {**data, 'name': 'такси'}).status_code, 409)
        self.assertEqual(len(self.client.get(url).json), 1)

    def test_reject_untrusted_host(self):
        self.assertEqual(self.client.get('/api/categories', headers={'Host': 'other.invalid'}).status_code, 400)

    def test_browser_shell_and_assets(self):
        with self.client.get('/') as page:
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'id="exchange"', page.data)
            self.assertIn(b'/static/plain.css', page.data)
            self.assertIn("frame-ancestors 'none'", page.headers['Content-Security-Policy'])
        for asset in ('plain.css', 'site.js'):
            with self.client.get('/static/' + asset) as resp:
                self.assertEqual(resp.status_code, 200)

    def test_income_expense_lifecycle_and_filters(self):
        expense = self.send('POST', '/api/categories', {'name': 'Еда', 'kind': 'expense'}).json['id']
        income = self.send('POST', '/api/categories', {'name': 'Подработка', 'kind': 'income'}).json['id']
        url = '/api/transactions'
        data = {'amount': '123.45', 'date': '2026-02-28', 'category_id': expense, 'kind': 'expense', 'note': 'Покупка'}
        for invalid in ({'amount': '0'}, {'amount': '1e2'}, {'date': '2026-02-29'}, {'category_id': True}, {'category_id': income}, {'category_id': 999}, {'amount': '0.001'}):
            self.assertEqual(self.send('POST', url, {**data, **invalid}).status_code, 400, invalid)
        self.assertEqual(self.client.get(url).json, [])
        first = self.send('POST', url, data)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json['amount'], '123.45')
        detail = first.headers['Location']
        second = self.send('POST', url, {**data, 'kind': 'income', 'category_id': income, 'date': '2026-03-01'})
        self.assertEqual(second.status_code, 201)
        self.assertEqual(self.client.get(url + '?kind=expense&from=2026-02-28&to=2026-02-28&category_id=' + str(expense)).json, [first.json])
        self.assertEqual(self.client.get(url + '?from=2026-04-01&to=2026-03-01').status_code, 400)
        self.assertEqual(self.send('PATCH', detail, {'amount': '9.9'}).json['amount'], '9.90')
        self.assertEqual(self.send('PATCH', detail, {'kind': 'income'}).status_code, 400)
        self.assertEqual(self.client.head(detail).status_code, 200)
        self.assertEqual(self.send('DELETE', f'/api/categories/{expense}').status_code, 409)
        self.assertEqual(self.send('PATCH', f'/api/categories/{expense}', {'name': 'Продукты'}).status_code, 200)
        self.assertEqual(self.client.get(detail).json['category_name'], 'Продукты')
        self.assertEqual(self.send('DELETE', detail).status_code, 204)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.send('DELETE', f'/api/categories/{expense}').status_code, 204)
        self.assertEqual(self.client.get(url).json, [second.json])


class AuthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.password = secrets.token_urlsafe(18)
        self.client = create_app(Path(tmp.name) / 'test.sqlite3', auth={
            'password_hash': generate_password_hash(self.password), 'session_key': secrets.token_hex(32),
        }).test_client()

    def csrf(self, url):
        with self.client.get(url) as r:
            return re.search(rb'name="csrf" value="([^"]+)"', r.data)[1].decode()

    def test_password_unlocks_site_api_and_excel_until_logout(self):
        self.assertEqual(self.client.get('/').location, '/login')
        for path in ('/api/transactions', '/api/categories', '/api/reports/excel', '/api/unknown'):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post('/api/categories', headers={'X-Finance-Request':'1'}, json={}).status_code, 401)
        token = self.csrf('/login')
        self.assertEqual(self.client.post('/login', data={'password': self.password}).status_code, 403)
        self.assertEqual(self.client.post('/login', data={'password': 'wrong', 'csrf': token}).status_code, 401)
        r = self.client.post('/login', data={'password': self.password, 'csrf': token})
        self.assertEqual((r.status_code, r.location), (303, '/'))
        self.assertIn('HttpOnly', r.headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', r.headers['Set-Cookie'])
        self.assertEqual(self.client.get('/api/categories').json, [])
        with self.client.get('/api/reports/excel') as r:
            self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.post('/logout').status_code, 403)
        self.assertEqual(self.client.post('/logout', data={'csrf':self.csrf('/')}).location, '/login')
        self.assertEqual(self.client.get('/api/categories').status_code, 401)

    def test_attempts_are_limited(self):
        token = self.csrf('/login')
        for _ in range(6):
            self.assertEqual(self.client.post('/login', data={'password':'wrong', 'csrf':token}).status_code, 401)
        self.assertEqual(self.client.post('/login', data={'password':self.password, 'csrf':token}).status_code, 429)

    def test_config_cannot_disable_auth_in_deployment(self):
        with tempfile.TemporaryDirectory() as d:
            conf, db = Path(d) / 'auth.json', Path(d) / 'demo.sqlite3'
            with patch.dict(os.environ, {'FINANCE_AUTH_CONFIG': str(conf), 'FINANCE_DATABASE': str(db)}):
                with self.assertRaises(FileNotFoundError):
                    create_app()
                conf.write_text('null')
                with self.assertRaises(ValueError):
                    create_app()
                self.assertFalse(db.exists())


class AnalyticsTest(unittest.TestCase):
    def test_selected_sqlite_rows_are_aggregated_without_extending_observed_span(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('''
                SELECT 1 AS id, 100 AS cents, '2024-01-15' AS spent_on,
                    2 AS category_id, 'expense' AS kind, '' AS note, 'Транспорт' AS category_name
                UNION ALL SELECT 2, 200, '2024-03-20', 1, 'income', '', 'Зарплата'
                UNION ALL SELECT 3, 300, '2024-03-21', 2, 'expense', '', 'Транспорт'
                UNION ALL SELECT 4, 400, '2024-06-01', 2, 'expense', '', 'Транспорт'
            ''').fetchall()
        result = analyze(reversed(rows), start='2023-12-01', end='2024-05-31')
        self.assertEqual(result['months'], [
            {'month': '2024-01', 'income_cents': 0, 'expense_cents': 100, 'count': 1},
            {'month': '2024-02', 'income_cents': 0, 'expense_cents': 0, 'count': 0},
            {'month': '2024-03', 'income_cents': 200, 'expense_cents': 300, 'count': 2},
        ])
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_default_periods_exclude_both_explicitly_partial_months(self):
        rows = [transaction(i, f'2024-{i:02}-15', i * 100) for i in range(1, 5)]
        comparison = analyze(rows, start='2024-01-08', end='2024-04-25')['comparison']
        self.assertEqual((comparison['base'], comparison['comparison'], comparison['delta_cents']),
                         ('2024-02', '2024-03', 100))

    def test_manual_comparison_reconciles_changed_new_and_disappearing_categories(self):
        rows = [transaction(1, '2024-01-10', 100), transaction(2, '2024-01-11', 101),
                transaction(3, '2024-04-10', 110), transaction(4, '2024-04-11', 110),
                transaction(5, '2024-04-12', 110),
                transaction(6, '2024-04-13', 42, category_id=2, category='Новая'),
                transaction(7, '2024-01-13', 100, category_id=3, category='Старая'),
                transaction(8, '2024-04-14', 999, kind='income'),
                transaction(9, '2024-04-16', 999)]
        comparison = analyze(rows, start='2024-01-03', end='2024-04-15',
                             base='2024-01', comparison='2024-04')['comparison']
        self.assertTrue(comparison['base_partial'])
        self.assertTrue(comparison['comparison_partial'])
        details = {row['category']: row for row in comparison['rows']}
        self.assertEqual(details['Продукты'], {
            'category': 'Продукты', 'base_cents': 201, 'comparison_cents': 330, 'delta_cents': 129,
            'count_base': 2, 'count_comparison': 3, 'avg_base_cents': 101, 'avg_comparison_cents': 110,
            'count_effect_cents': 105, 'amount_effect_cents': 24,
        })
        self.assertEqual((details['Новая']['count_effect_cents'], details['Новая']['amount_effect_cents']), (42, 0))
        self.assertEqual((details['Старая']['count_effect_cents'], details['Старая']['amount_effect_cents']), (-100, 0))
        self.assertIsNone(details['Новая']['avg_base_cents'])
        self.assertEqual(comparison['delta_cents'], 71)
        self.assertEqual(sum(r['count_effect_cents'] + r['amount_effect_cents'] for r in details.values()), 71)

    def test_unobserved_manual_month_is_not_assumed_to_be_zero(self):
        rows = [transaction(1, '2024-01-02', 100), transaction(2, '2024-03-02', 500)]
        result = analyze(rows, base='2023-12', comparison='2024-03')['comparison']
        self.assertEqual((result['base'], result['comparison'], result['delta_cents'], result['rows']),
                         (None, None, None, []))
        self.assertTrue(result['reason'])

    def test_interior_zero_month_can_be_compared(self):
        rows = [transaction(1, '2024-01-02', 100), transaction(2, '2024-03-02', 500)]
        result = analyze(rows, base='2024-02', comparison='2024-03')['comparison']
        self.assertEqual((result['base'], result['comparison'], result['delta_cents']), ('2024-02', '2024-03', 500))

    def test_iqr_flags_only_expenses_in_sufficiently_sampled_categories(self):
        rows = [transaction(i, '2024-01-15', cents, note='для проверки')
                for i, cents in enumerate((10, 100, 100, 100, 110, 110, 110, 1000), 1)]
        rows += [transaction(i, '2024-01-15', 1 if i < 16 else 1_000_000,
                             category_id=2, category='Связь') for i in range(10, 17)]
        rows += [transaction(20, '2024-01-15', 100_000, kind='income'),
                 transaction(21, '2024-02-01', 100_000)]
        result = analyze(rows, end='2024-01-31')
        self.assertEqual(result['anomalies'], [
            dict(id=i, date='2024-01-15', category='Продукты', amount_cents=cents,
                 q1_cents=100, q3_cents=110, upper_cents=125, lower_cents=85,
                 sample_count=8, note='для проверки') for i, cents in ((1, 10), (8, 1000))
        ])
        self.assertEqual(result['months'][0]['expense_cents'], sum(r['cents'] for r in rows[:15]))

    def test_forecast_scores_identical_expanding_windows_with_an_interior_zero(self):
        rows = [transaction(i, f'2024-{i:02}-15', cents)
                for i, cents in enumerate((100, 200, 0, 400, 500, 600, 90_000), 1) if cents]
        result = analyze(rows, end='2024-07-20')['forecast']
        self.assertEqual(result['training_months'], [f'2024-{i:02}' for i in range(1, 7)])
        self.assertEqual(result['validation']['count'], 3)
        self.assertEqual((result['validation']['first_test_month'], result['validation']['last_test_month']),
                         ('2024-04', '2024-06'))
        self.assertEqual(result['scores'], {'naive': 200, 'moving_average_3': 300, 'linear_trend': 610 / 3})
        self.assertEqual((result['next_month'], result['prediction_cents'], result['model']),
                         ('2024-07', 600, 'naive'))

    def test_forecast_refits_the_winning_linear_trend_on_all_complete_months(self):
        rows = [transaction(i, f'2024-{i + 7:02}-15', i * 100) for i in range(1, 6)]
        result = analyze(rows)['forecast']
        self.assertEqual(result['scores'], {'naive': 100, 'moving_average_3': 200, 'linear_trend': 0})
        self.assertEqual((result['next_month'], result['prediction_cents'], result['model']),
                         ('2025-01', 600, 'linear_trend'))

    def test_forecast_requires_two_validation_folds(self):
        rows = [transaction(i, f'2024-{i:02}-15', 100) for i in range(1, 5)]
        result = analyze(rows)['forecast']
        self.assertIsNone(result['prediction_cents'])
        self.assertIsNone(result['model'])
        self.assertEqual(result['scores'], {})
        self.assertTrue(result['reason'])

    def test_forecast_does_not_fit_selected_income_only(self):
        rows = [transaction(i, f'2024-{i:02}-15', 100, kind='income') for i in range(1, 7)]
        result = analyze(rows)['forecast']
        self.assertIsNone(result['prediction_cents'])
        self.assertTrue(result['reason'])

    def test_current_calendar_month_is_partial_even_without_date_filters(self):
        today = date.today()
        month = today.strftime('%Y-%m')
        prev_year, prev_month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        previous = f'{prev_year:04d}-{prev_month:02d}'
        rows = [transaction(1, previous + '-15', 100), transaction(2, month + '-01', 200)]
        result = analyze(rows)
        self.assertEqual(result['forecast']['training_months'], [previous])
        self.assertIsNone(result['comparison']['comparison'])


def transaction(ident, day, cents, *, category_id=1, category='Продукты', kind='expense', note=''):
    return dict(id=ident, spent_on=day, cents=cents, kind=kind, note=note,
                category_id=category_id, category_name=category)


class AnalyticsPageTest(unittest.TestCase):
    def test_analysis_uses_journal_styles_and_links_back_to_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = create_app(Path(tmp) / 'test.sqlite').test_client()
            with client.get('/') as journal, client.get('/analytics') as analysis:
                for page in (journal, analysis):
                    self.assertIn(b'/static/plain.css', page.data)
                    self.assertIn(b'class="journal-header"', page.data)
                    self.assertIn(b'aria-current="page"', page.data)
                self.assertIn(b'href="/#transactions-title"', analysis.data)

    def test_thresholds_have_plain_language_help_and_optional_method_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = create_app(Path(tmp) / 'test.sqlite').test_client()
            with client.get('/analytics') as response:
                page = response.get_data(as_text=True)
                self.assertNotIn('Границы IQR, ₽', page)
                self.assertIn('Пороги необычной суммы, ₽', page)
                self.assertIn('меньше нижнего или больше верхнего порога', page)
                self.assertIn('не менее 8 расходов', page)
                self.assertIn('aria-describedby="anomaly-help"', page)
                self.assertIn('<summary>Как считаются пороги</summary>', page)
                self.assertIn('Q1 − 1,5 × IQR', page)
                self.assertIn('Q3 + 1,5 × IQR', page)

    def test_journal_links_to_a_same_origin_analytics_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = create_app(Path(tmp) / 'test.sqlite').test_client()
            self.assertIn(b'href="/analytics"', client.get('/').data)
            with client.get('/analytics') as response:
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'/static/analytics.js', response.data)
                for name in ('analytics-filters', 'analysis-export', 'import-preview', 'import-commit', 'comparison-rows', 'anomaly-rows', 'forecast-rows'):
                    self.assertIn(f'id="{name}"'.encode(), response.data)
            with client.get('/static/analytics.js') as js:
                self.assertEqual(js.status_code, 200)
                self.assertIn(b'/api/reports/excel', js.data)

    def test_api_comparison_and_single_excel_export_agree(self):
        import io
        import zipfile
        from xml.etree import ElementTree as ET
        with tempfile.TemporaryDirectory() as tmp:
            client = create_app(Path(tmp) / 'test.sqlite').test_client()
            headers = {'X-Finance-Request': '1'}
            category = client.post('/api/categories', json={'name':'Кафе','kind':'expense'}, headers=headers).json['id']
            for day, amount in [('2026-03-16','100'),('2026-04-04','120'),('2026-04-19','130')]:
                res = client.post('/api/transactions', json={'kind':'expense','category_id':category,'date':day,'amount':amount}, headers=headers)
                self.assertEqual(res.status_code, 201)
            query = '?base=2026-03&comparison=2026-04&from=2026-03-01&to=2026-04-30'
            api = client.get('/api/analytics' + query)
            self.assertEqual(api.status_code, 200)
            self.assertEqual(api.json['comparison']['delta_cents'], 15000)
            self.assertEqual(client.get('/api/analytics?base=2026-03&comparison=2026-03').status_code, 400)
            self.assertEqual(client.get('/api/analytics?comparison=2026-03').status_code, 400)
            self.assertEqual(client.get('/api/analytics?page=1').status_code, 400)
            with client.get('/api/reports/excel' + query) as response:
                self.assertEqual(response.status_code, 200)
                self.assertIn('finance-report.xlsx', response.headers['Content-Disposition'])
                with zipfile.ZipFile(io.BytesIO(response.data)) as excel:
                    root = ET.fromstring(excel.read('xl/workbook.xml'))
                    names = {node.attrib['name'] for node in root.findall('.//{*}sheet')}
                    self.assertTrue({'Сводка','Операции','По категориям'} <= names)
                    self.assertGreaterEqual(len(names), 6)
                    self.assertIsNone(excel.testzip())

    def test_import_routes_share_csrf_boundary_and_preview_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = create_app(Path(tmp) / 'test.sqlite').test_client()
            csv = 'date;amount;kind;category;note\n2026-11-24;485,50;expense;Кафе;Покупка\n'
            headers = {'X-Finance-Request': '1'}
            self.assertEqual(client.post('/api/import/commit', json={'csv':csv}).status_code, 403)
            self.assertEqual(client.post('/api/import/commit', json={'csv':csv}, headers={**headers, 'Origin':'https://else.invalid'}).status_code, 403)
            res = client.post('/api/import/preview', json={'csv':csv}, headers=headers)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json['summary']['valid'], 1)
            self.assertEqual(client.get('/api/transactions').json, [])
            self.assertEqual(client.get('/api/categories').json, [])
            res = client.post('/api/import/commit', json={'csv':csv}, headers=headers)
            self.assertIn(res.status_code, (200, 201))
            self.assertEqual(res.json['inserted'], 1)
            self.assertEqual(client.get('/api/transactions').json[0]['amount'], '485.50')


HEADER = 'date;amount;kind;category;note\n'


class StatementImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.sqlite3'
        self.client = self.make_app().test_client()

    def make_app(self, **kwargs):
        app = create_app(self.path, **kwargs)
        app.testing = True
        if not any(rule.rule == '/api/import/preview' for rule in app.url_map.iter_rules()):

            def db():
                if 'import_db' not in g:
                    g.import_db = sqlite3.connect(self.path)
                    g.import_db.execute('PRAGMA foreign_keys=ON')
                return g.import_db

            @app.teardown_appcontext
            def close_import_db(_error):
                if (con := g.pop('import_db', None)) is not None:
                    con.close()

            register_import(app, db, iso_date, transaction_values, category_name)
        return app

    def upload(self, action, csv_text):
        return self.post(f'/api/import/{action}', {'csv': csv_text})

    def post(self, url, data):
        return self.client.post(url, json=data, headers={'X-Finance-Request': '1', 'Origin': 'http://localhost'})

    def stored(self):
        with closing(sqlite3.connect(self.path)) as con:
            return (
                con.execute('SELECT name,name_key,kind FROM categories ORDER BY id').fetchall(),
                con.execute('SELECT cents,spent_on,category_id,kind,note FROM transactions ORDER BY id').fetchall(),
            )

    def test_preview_reads_bom_and_decimal_comma_without_writing(self):
        response = self.upload('preview', '\ufeff' + HEADER + '2026-02-28;001,2;expense; Еда ; "ignored"\n')
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['summary'], {'valid': 1, 'invalid': 0, 'duplicates': 0, 'transfers': 0})
        self.assertEqual(response.json['total'], 1)
        self.assertEqual(response.json['rows'], [dict(line=2, status='valid', detail=response.json['rows'][0]['detail'], date='2026-02-28', category='Еда', amount='1.20')])
        self.assertIsInstance(response.json['rows'][0]['detail'], str)
        self.assertEqual(self.stored(), ([], []))

    def test_deeply_nested_json_is_rejected_without_writing(self):
        data = b'{"csv":' + b'[' * 5000 + b'0' + b']' * 5000 + b'}'
        response = self.client.post('/api/import/commit', data=data, content_type='application/json',
                                    headers={'X-Finance-Request': '1'})
        self.assertEqual(response.status_code, 400, response.json)
        self.assertEqual(self.stored(), ([], []))

    def test_concurrent_commits_insert_the_same_row_only_once(self):
        barrier = Barrier(2, timeout=5)
        app = self.client.application
        data = {'csv': HEADER + '2026-03-01;0.10;expense;Category;same\n'}

        def commit():
            client = app.test_client()
            barrier.wait()
            response = client.post('/api/import/commit', json=data, headers={'X-Finance-Request': '1'})
            self.assertEqual(response.status_code, 200, response.json)
            return response.json['inserted']

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(commit) for _ in range(2)]
            self.assertEqual(sorted(job.result() for job in requests), [0, 1])
        self.assertEqual(self.stored(), ([('Category', 'category', 'expense')],
                                         [(10, '2026-03-01', 1, 'expense', 'same')]))

    def test_password_gate_rejects_anonymous_imports_even_with_mutation_header(self):
        app = self.make_app(auth={'password_hash': generate_password_hash(secrets.token_urlsafe(18)),
                                  'session_key': secrets.token_hex(32)})
        for action in ('preview', 'commit'):
            response = app.test_client().post('/api/import/' + action, json={'csv': HEADER},
                                              headers={'X-Finance-Request': '1'})
            self.assertEqual(response.status_code, 401, response.json)
        self.assertEqual(self.stored(), ([], []))

    def test_commit_revalidates_exact_duplicates_with_normalized_category_and_note(self):
        first = 'date,amount,kind,category,note\r\n2026-03-01,"0,10",expense,Café,"Один, ""круг"" ☕"\r\n'
        self.assertEqual(self.upload('preview', first).json['summary']['valid'], 1)
        category = self.post('/api/categories', {'name': 'cafe\u0301', 'kind': 'expense'}).json['id']
        existing = dict(date='2026-03-01', amount='0.1', kind='expense', category_id=category, note='Один, "круг" ☕')
        self.assertEqual(self.post('/api/transactions', existing).status_code, 201)
        source = first + (
            '2026-03-01,0.10,expense,CAFÉ,"Один, ""круг"" ☕"\r\n'
            '2026-03-01,0.10,expense,CAFÉ,Другой комментарий\r\n'
            '2026-03-02,9999999999.99,income,Работа,Доход\r\n'
            '2026-03-02,0999999999.9,income,работа,Доход\r\n'
            '2026-03-02,9999999999.99,income,работа,Доход\r\n'
            '2026-03-03,6,transfer,Переводы,Не записывать\r\n'
            '2026-02-29,3,expense,Не создавать,Плохая дата\r\n'
        )
        expected = dict(valid=3, invalid=1, duplicates=3, transfers=1)
        report = self.upload('preview', source).json
        self.assertEqual(report['summary'], expected)
        self.assertEqual([r['status'] for r in report['rows']], ['duplicate', 'duplicate', 'valid', 'valid', 'valid', 'duplicate', 'transfer', 'invalid'])
        result = self.upload('commit', source)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json, {**report, 'inserted': 3})
        self.assertEqual(self.stored(), (
            [('café', 'café', 'expense'), ('Работа', 'работа', 'income')],
            [(10, '2026-03-01', category, 'expense', 'Один, "круг" ☕'),
             (10, '2026-03-01', category, 'expense', 'Другой комментарий'),
             (999999999999, '2026-03-02', category + 1, 'income', 'Доход'),
             (99999999990, '2026-03-02', category + 1, 'income', 'Доход')],
        ))
        replay = self.upload('commit', source).json
        self.assertEqual(replay['inserted'], 0)
        self.assertEqual(replay['summary'], dict(valid=0, invalid=1, duplicates=6, transfers=1))
        self.assertEqual(len(self.stored()[1]), 4)

    def test_unexpected_insert_failure_rolls_back_transactions_and_categories(self):
        with closing(sqlite3.connect(self.path)) as con:
            con.executescript('''
                CREATE TRIGGER reject_transaction BEFORE INSERT ON transactions
                WHEN new.note = 'reject' BEGIN SELECT RAISE(ABORT, 'rejected'); END;
            ''')
        source = HEADER + '2026-05-01;5;expense;first;ok\n2026-05-02;5;expense;second;reject\n'
        with self.assertRaises(sqlite3.IntegrityError):
            self.upload('commit', source)
        self.assertEqual(self.stored(), ([], []))

    def test_enforces_physical_data_line_limit_and_caps_display(self):
        line = '2026-05-01;0;expense;ignored;bad amount\n'
        full = HEADER + line * 1200
        report = self.upload('preview', full).json
        self.assertEqual(report['total'], 1200)
        self.assertEqual(report['summary'], dict(valid=0, invalid=1200, duplicates=0, transfers=0))
        self.assertEqual(len(report['rows']), 100)
        self.assertEqual(report['rows'][-1]['line'], 101)
        self.assertEqual(self.upload('commit', full + line).status_code, 413)
        self.assertEqual(self.upload('preview', HEADER + '2026-05-01;1;expense;Cat;"' + '\n' * 1200 + 'end"').status_code, 413)
        self.assertEqual(self.stored(), ([], []))

    def test_json_body_cap_is_local_to_both_import_routes(self):
        headers = {'X-Finance-Request': '1'}
        body = b'{"csv":"date;amount;kind;category;note"}'
        at_cap = body.ljust(256 * 1024, b' ')
        for action in ('preview', 'commit'):
            with self.subTest(action=action):
                url = '/api/import/' + action
                response = self.client.post(url, data=at_cap, content_type='application/json', headers=headers)
                self.assertEqual(response.status_code, 200, response.json)
                response = self.client.post(url, data=at_cap + b' ', content_type='application/json', headers=headers)
                self.assertEqual(response.status_code, 413, response.json)
                self.assertIn('error', response.json)
        self.assertEqual(self.client.post('/api/categories', data=at_cap, content_type='application/json', headers=headers).status_code, 413)

    def test_rejects_bad_envelopes_headers_and_malformed_quoting(self):
        for data in (None, [], {}, {'csv': 5}, {'csv': HEADER, 'more': True},
                     {'csv': 'date;kind;amount;category;note\n'},
                     {'csv': HEADER + '2026-05-01;1;expense;ok;good\n2026-05-02;1;expense;bad;"unclosed'}):
            with self.subTest(data=data):
                self.assertEqual(self.post('/api/import/commit', data).status_code, 400 if data is not None else 415)
        response = self.client.post('/api/import/commit', data=b'{"csv":"date;amount;kind;category;note\\n\\ud800"}',
                                    content_type='application/json', headers={'X-Finance-Request': '1'})
        self.assertEqual(response.status_code, 400, response.json)
        self.assertEqual(self.stored(), ([], []))

    def test_invalid_rows_never_write_and_quoted_text_is_stored_literally(self):
        source = HEADER + (
            '2026-05-01;1e2;expense;No exponent;\n'
            '2026-05-01;0.001;expense;No subcent;\n'
            '2026-05-01;-1;expense;No negative;\n'
            '2026-05-01;1;bad kind;No kind;\n'
            '2026-05-01;1;expense;Null\x00category;\n'
            '2026-05-01;1;expense;Null note;bad\x00note\n'
            '2026-05-01;1;expense;Multiline;"bad\nnote"\n'
            '2026-05-01;1;expense;Too many fields;x;y\n'
            '2026-05-01;1;expense;"<svg/onload=alert(1)>";"=HYPERLINK(""x"");😀"\n'
        )
        report = self.upload('commit', source).json
        self.assertEqual(report['summary'], dict(valid=1, invalid=8, duplicates=0, transfers=0))
        self.assertEqual(report['rows'][-1]['line'], 11)
        self.assertEqual(report['inserted'], 1)
        self.assertEqual(self.stored(), (
            [('<svg/onload=alert(1)>', '<svg/onload=alert(1)>', 'expense')],
            [(100, '2026-05-01', 1, 'expense', '=HYPERLINK("x");😀')],
        ))

    def test_existing_mutation_header_and_origin_checks_apply_to_both_routes(self):
        source = {'csv': HEADER + '2026-05-01;1;expense;Category;\n'}
        for action in ('preview', 'commit'):
            with self.subTest(action=action):
                url = '/api/import/' + action
                self.assertEqual(self.client.post(url, json=source).status_code, 403)
                for headers in ({'Origin': 'http://example.invalid'}, {'Sec-Fetch-Site': 'cross-site'}):
                    self.assertEqual(self.client.post(url, json=source, headers={**headers, 'X-Finance-Request': '1'}).status_code, 403)
        self.assertEqual(self.stored(), ([], []))


NS = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'test.sqlite3'
        self.client = create_app(self.db).test_client()

    def test_xlsx_is_filtered_accurate_and_has_two_charts(self):
        seed(self.db)
        with self.client.get('/api/reports/excel?from=2026-12-01&to=2026-12-03') as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            self.assertIn('finance-report.xlsx', response.headers['Content-Disposition'])
            with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                self.assertIsNone(z.testzip())
                book = ET.fromstring(z.read('xl/workbook.xml'))
                self.assertEqual([x.attrib['name'] for x in book.findall('s:sheets/s:sheet', NS)],
                                 ['Сводка', 'Операции', 'По категориям', 'Сравнение', 'Аномалии', 'Прогноз'])
                self.assertEqual(sum(name.startswith('xl/charts/chart') for name in z.namelist()), 2)
                summary = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
                values = {cell.attrib['r']:cell.findtext('s:v', namespaces=NS) for cell in summary.findall('.//s:c',NS)}
                self.assertEqual([float(values[c]) for c in ('B3', 'C3', 'D3')], [5800.0, 3284.5, 2515.5])
                formatting = summary.find('s:conditionalFormatting', NS)
                self.assertIsNotNone(formatting)
                self.assertEqual(formatting.attrib['sqref'], 'D3:D4')
                styles = ET.fromstring(z.read('xl/styles.xml'))
                dxfs = styles.findall('s:dxfs/s:dxf', NS)
                rules = {r.attrib['operator']: (r.findtext('s:formula', namespaces=NS),
                         dxfs[int(r.attrib['dxfId'])].find('s:font/s:color', NS).attrib['rgb'])
                         for r in formatting.findall('s:cfRule', NS)}
                self.assertEqual(rules, {'greaterThan': ('0', 'FF006400'), 'lessThan': ('0', 'FFB91C1C')})
                ops = ET.fromstring(z.read('xl/worksheets/sheet2.xml'))
                self.assertEqual(len(ops.findall('s:sheetData/s:row', NS)), 3)

    def test_full_export_ignores_list_pagination_and_empty_file_opens(self):
        def row_count(response):
            self.assertEqual(response.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                return len(ET.fromstring(z.read('xl/worksheets/sheet2.xml')).findall('s:sheetData/s:row', NS))
        with self.client.get('/api/reports/excel') as response:
            self.assertEqual(row_count(response), 1)
        seed(self.db)
        with self.client.get('/api/reports/excel') as response:
            self.assertEqual(row_count(response), 58)
        with self.client.get('/api/reports/excel?from=2026-12-31&to=2026-01-01') as response:
            self.assertEqual(response.status_code, 400)

    def test_text_does_not_turn_into_formulas_or_links(self):
        headers = {'X-Finance-Request': '1'}
        self.client.post('/api/categories', json={'name':'=2+2','kind':'income'}, headers=headers)
        self.client.post('/api/transactions', json={'amount':'1.00','date':'2026-12-01','category_id':1,'kind':'income','note':'https://example.com'}, headers=headers)
        with self.client.get('/api/reports/excel') as response, zipfile.ZipFile(io.BytesIO(response.data)) as z:
            ops = ET.fromstring(z.read('xl/worksheets/sheet2.xml'))
            self.assertEqual(ops.findall('.//s:f', NS), [])
            self.assertEqual(ops.findall('.//s:hyperlink', NS), [])
            strings = z.read('xl/sharedStrings.xml').decode()
            self.assertIn('=2+2', strings)
            self.assertIn('https://example.com', strings)


LEGACY_SHEETS = ['Сводка', 'Операции', 'По категориям']


ANALYSIS_SHEETS = ['Сравнение', 'Аномалии', 'Прогноз']


def sheet_names(book):
    root = ET.fromstring(book.read('xl/workbook.xml'))
    return [sheet.get('name') for sheet in root.findall('s:sheets/s:sheet', NS)]


def cells(book, sheet):
    root = ET.fromstring(book.read(f'xl/worksheets/sheet{sheet}.xml'))
    strings = ET.fromstring(book.read('xl/sharedStrings.xml'))
    shared = [''.join(item.itertext()) for item in strings.findall('s:si', NS)]
    cells = {}
    for cell in root.findall('.//s:c', NS):
        value = cell.findtext('s:v', namespaces=NS)
        if value is not None:
            cells[cell.get('r')] = shared[int(value)] if cell.get('t') == 's' else float(value)
    return cells


def chart_count(book):
    return sum(name.startswith('xl/charts/chart') for name in book.namelist())


class ReportAnalyticsTest(unittest.TestCase):
    def test_explicit_empty_analysis_adds_readable_sheets_without_charts(self):
        with zipfile.ZipFile(workbook([], analysis=analyze([]))) as book:
            self.assertIsNone(book.testzip())
            self.assertEqual(sheet_names(book), LEGACY_SHEETS + ANALYSIS_SHEETS)
            self.assertEqual(chart_count(book), 0)
            self.assertIn(analyze([])['forecast']['reason'], cells(book, 6).values())

    def test_analysis_is_appended_without_changing_legacy_worksheet_xml(self):
        rows = [transaction(1, '2024-01-01', 1250)]
        with zipfile.ZipFile(workbook(rows)) as legacy, zipfile.ZipFile(workbook(rows, analyze(rows))) as extended:
            self.assertEqual(sheet_names(legacy), LEGACY_SHEETS)
            self.assertEqual(chart_count(legacy), chart_count(extended))
            for i in range(1, 4):
                path = f'xl/worksheets/sheet{i}.xml'
                self.assertEqual(legacy.read(path), extended.read(path))

    def test_populated_workbook_serializes_the_provided_analysis_and_charts(self):
        rows = [transaction(i, f'2024-{i:02}-15', i * 100) for i in range(1, 7)]
        rows += [transaction(i + 10, f'2024-{i:02}-15', 500, category_id=2, category='Сервис') for i in range(1, 7)]
        rows += [transaction(i, '2024-03-15', 300) for i in range(21, 28)]
        rows += [transaction(50, '2024-03-15', 100_000, note='=1+1')]
        analysis = analyze(rows, base='2024-04', comparison='2024-05')
        analysis['forecast']['prediction_cents'] = 123456  # prove this report does not recompute analysis
        with zipfile.ZipFile(workbook(rows, analysis=analysis)) as book:
            self.assertEqual(sheet_names(book), LEGACY_SHEETS + ANALYSIS_SHEETS)
            self.assertEqual(chart_count(book), 4)
            compare_values = cells(book, 4)
            self.assertIn('2024-04', compare_values.values())
            self.assertIn('2024-05', compare_values.values())
            first = analysis['comparison']['rows'][0]
            self.assertEqual([compare_values[col + '9'] for col in 'ABCD'],
                             [first['category'], first['base_cents'] / 100, first['comparison_cents'] / 100,
                              first['delta_cents'] / 100])
            anomaly_values = cells(book, 5)
            self.assertIn('50', anomaly_values.values())
            self.assertIn('=1+1', anomaly_values.values())
            root = ET.fromstring(book.read('xl/worksheets/sheet5.xml'))
            self.assertEqual(root.findall('.//s:f', NS), [])
            forecast_values = cells(book, 6)
            self.assertIn(1234.56, forecast_values.values())
            self.assertIn('2024-07', forecast_values.values())


class SeedTest(unittest.TestCase):
    def test_seed_is_complete_and_refuses_second_run(self):
        from app import create_app
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'test.sqlite3'
            client = create_app(path).test_client()
            self.assertEqual(seed(path), (8, 57))
            categories = client.get('/api/categories').json
            first = client.get('/api/transactions')
            second = client.get('/api/transactions?page=2')
            rows = first.json + second.json
            self.assertEqual(first.headers['X-Has-More'], '1')
            self.assertEqual(second.headers['X-Has-More'], '0')
            self.assertEqual(len(rows), 57)
            self.assertEqual({r['category_id'] for r in rows}, {c['id'] for c in categories})
            self.assertEqual({r['date'][:7] for r in rows}, {f'2026-{m:02}' for m in range(1, 13)})
            with self.assertRaises(OccupiedDatabase):
                seed(path)
            with closing(sqlite3.connect(path)) as con:
                self.assertEqual(con.execute('SELECT count(*) FROM transactions').fetchone()[0], 57)
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_refuses_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.sqlite3'
            with self.assertRaises(sqlite3.OperationalError):
                seed(path)
            self.assertFalse(path.exists())

    def test_append_adds_varied_dated_rows_without_touching_existing(self):
        from app import create_app
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'test.sqlite3'
            create_app(path)
            seed(path)
            with closing(sqlite3.connect(path)) as con:
                original = con.execute('SELECT * FROM transactions ORDER BY id').fetchall()
                self.assertEqual(append_demo(path), 112)
                self.assertEqual(append_demo(path), 0)
                self.assertEqual(con.execute('SELECT * FROM transactions WHERE id<=57 ORDER BY id').fetchall(), original)
                self.assertEqual(con.execute('SELECT count(*), count(DISTINCT spent_on) FROM transactions').fetchone(), (169, 169))
                balances = [b for b, in con.execute("SELECT sum(CASE kind WHEN 'income' THEN cents ELSE -cents END) FROM transactions GROUP BY substr(spent_on,1,7)")]
                self.assertLess(min(balances), 0)
                self.assertGreater(max(balances), 0)


SCRIPT = Path(__file__).resolve().parents[1] / 'seed_analytics_demo.py'


XLSX_NS = {'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def run_seed(*args, **kwargs):
    return subprocess.run([sys.executable, '-B', str(SCRIPT), *map(str, args)],
                          capture_output=True, text=True, **kwargs)


def snapshot(path):
    with closing(sqlite3.connect(path)) as con:
        return con.execute('''
            SELECT t.spent_on, t.cents, t.kind, c.name, t.note
            FROM transactions AS t JOIN categories AS c ON c.id=t.category_id
            ORDER BY t.id
        ''').fetchall()


class AnalyticsDemoSeedTest(unittest.TestCase):
    def test_example_csv_has_four_distinct_demo_cases(self):
        with tempfile.TemporaryDirectory() as d:
            path, example = (Path(d) / name for name in ('demo.sqlite3', 'example.csv'))
            result = run_seed(path, '--example-csv', example)
            self.assertEqual(result.returncode, 0, result.stderr)
            source = example.read_bytes().decode('utf-8')
            self.assertEqual(source.splitlines()[0], 'date;amount;kind;category;note')
            valid, transfer, invalid, duplicate = list(csv.DictReader(io.StringIO(source), delimiter=';'))
            self.assertEqual((valid['date'], valid['amount'], valid['kind'], valid['category']),
                             ('2026-11-30', '365.50', 'expense', 'Кафе'))
            self.assertEqual(transfer['kind'], 'transfer')
            self.assertEqual(invalid['date'], '2026-11-31')
            rows = snapshot(path)
            self.assertIn((duplicate['date'], 6249000, duplicate['kind'], duplicate['category'], duplicate['note']), rows)
            self.assertEqual(duplicate['amount'], '62490.00')
            self.assertNotIn((valid['date'], 36550, valid['kind'], valid['category'], valid['note']), rows)

    def test_example_csv_never_overwrites_an_occupied_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            database = root / 'new.sqlite3'
            csv_path = root / 'existing.csv'
            csv_path.write_bytes(b'preserve my CSV')
            csv_link = root / 'link.csv'
            target = root / 'absent.csv'
            csv_link.symlink_to(target)
            for path in (csv_path, csv_link, database, root / (database.name + '-wal')):
                with self.subTest(path=path.name):
                    result = run_seed(database, '--example-csv', path)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertFalse(database.exists())
            self.assertEqual(csv_path.read_bytes(), b'preserve my CSV')
            self.assertEqual(csv_link.readlink(), target)
            self.assertFalse(target.exists())

    def test_refuses_any_occupied_database_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            existing = root / 'existing.sqlite3'
            existing.write_bytes(b'preserve this file verbatim')
            link = root / 'link.sqlite3'
            link.symlink_to(existing)
            absent = root / 'absent.sqlite3'
            dangling = root / 'dangling.sqlite3'
            dangling.symlink_to(absent)
            directory = root / 'directory.sqlite3'
            directory.mkdir()
            for path in (existing, link, dangling, directory):
                with self.subTest(path=path.name):
                    result = run_seed(path)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertEqual(existing.read_bytes(), b'preserve this file verbatim')
            self.assertEqual(link.readlink(), existing)
            self.assertEqual(dangling.readlink(), absent)
            self.assertFalse(absent.exists())
            self.assertEqual(list(directory.iterdir()), [])

    def test_refuses_configured_main_database_even_if_missing(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            main = root / 'production.sqlite3'
            alias = root / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            env = dict(os.environ, FINANCE_DATABASE=str(main))
            result = run_seed(alias / main.name, env=env)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertFalse(main.exists())

    def test_refuses_orphan_sqlite_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'new.sqlite3'
            journal = path.with_name(path.name + '-journal')
            journal.write_bytes(b'untouched journal')
            result = run_seed(path)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertFalse(path.exists())
            self.assertEqual(journal.read_bytes(), b'untouched journal')

    def test_app_factory_only_initializes_schema(self):
        from app import create_app

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'app.sqlite3'
            client = create_app(path).test_client()
            self.assertEqual(client.get('/api/categories').json, [])
            self.assertEqual(client.get('/api/transactions').json, [])

    def test_cli_builds_reproducible_analytics_snapshot(self):
        from app import create_app

        with tempfile.TemporaryDirectory() as d:
            first, second = (Path(d) / name for name in ('one.sqlite3', 'two.sqlite3'))
            for path in (first, second):
                result = run_seed(path)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(path.is_file())
            rows = snapshot(first)
            self.assertEqual(rows, snapshot(second))
            self.assertGreater(len(rows), 700)
            self.assertLess(len(rows), 5000)
            self.assertEqual(len(rows), 1151)
            self.assertEqual(len(set(rows)), len(rows))
            monthly = Counter(row[0][:7] for row in rows)
            expected_months = [f'{year}-{month:02}' for year, months in
                               ((2025, range(2, 13)), (2026, range(1, 12))) for month in months]
            self.assertEqual(sorted(monthly), expected_months)
            self.assertEqual([monthly[month] for month in expected_months],
                             [50, 51, 53, 54, 52, 55, 51, 55, 55, 55, 53,
                              52, 53, 50, 48, 53, 51, 50, 51, 53, 51, 55])
            self.assertEqual(len({r[3] for r in rows if r[2] == 'income'}), 3)
            self.assertEqual(len({r[3] for r in rows if r[2] == 'expense'}), 8)

            def amounts(month, category):
                return [r[1] for r in rows if r[0].startswith(month) and r[3] == category]

            oct_cafe, nov_cafe = (amounts(m, 'Кафе') for m in ('2026-10', '2026-11'))
            self.assertEqual((len(oct_cafe), sum(oct_cafe)), (7, 398979))
            self.assertEqual((len(nov_cafe), sum(nov_cafe)), (15, 1400514))
            self.assertEqual([sum(amounts(m, 'Транспорт')) for m in ('2026-10', '2026-11')],
                             [337500, 188779])
            self.assertEqual(amounts('2026-10', 'Связь'), amounts('2026-11', 'Связь'))
            for month in ('2026-10', '2026-11'):
                self.assertGreaterEqual(len(amounts(month, 'Продукты')), 10)
                self.assertGreaterEqual(len(set(amounts(month, 'Продукты'))), 8)
            household = [r for r in rows if r[3] == 'Дом и быт']
            largest = max(household, key=lambda row: row[1])
            self.assertEqual(largest, ('2026-11-18', 6249000, 'expense', 'Дом и быт',
                                       'Разовая замена сломанного холодильника (демо)'))
            self.assertGreater(largest[1], 10 * max(r[1] for r in household if r != largest))
            self.assertGreaterEqual(len(amounts('2026-11', 'Дом и быт')), 7)
            with closing(sqlite3.connect(first)) as con:
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
            with create_app(first).test_client().get('/api/reports/excel') as export:
                self.assertEqual(export.status_code, 200)
                with ZipFile(io.BytesIO(export.data)) as book:
                    sheet = ElementTree.fromstring(book.read('xl/worksheets/sheet2.xml'))
                    self.assertEqual(len(sheet.findall('x:sheetData/x:row', XLSX_NS)), 1152)
