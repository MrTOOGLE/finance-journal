from collections import defaultdict
from io import BytesIO

from xlsxwriter import Workbook

from analytics import ANOMALY_MIN_SAMPLES, MODEL_LABELS

LABELS = {'income': 'Доход', 'expense': 'Расход'}


def workbook(rows, analysis=None):
    """Export the ledger, appending analysis sheets only when supplied."""
    out = BytesIO()
    months = defaultdict(lambda: [0, 0])
    categories = defaultdict(int)
    with Workbook(out, {'in_memory': True, 'strings_to_formulas': False,
                        'strings_to_urls': False, 'strings_to_numbers': False}) as book:
        summary = book.add_worksheet('Сводка')
        ops = book.add_worksheet('Операции')
        cats = book.add_worksheet('По категориям')
        bold = book.add_format({'bold': True})
        money = book.add_format({'num_format': '#,##0.00'})
        ops.write_row(0, 0, ['ID', 'Дата', 'Тип', 'Категория', 'Сумма, ₽', 'Комментарий'], bold)
        for idx, row in enumerate(rows, 1):
            cents, kind, month = row['cents'], row['kind'], row['spent_on'][:7]
            months[month][0 if kind == 'income' else 1] += cents
            categories[(kind, row['category_name'])] += cents
            ops.write_row(idx, 0, [row['id'], row['spent_on'], LABELS[kind], row['category_name']])
            ops.write_number(idx, 4, cents/100, money)
            ops.write_string(idx, 5, row['note'])
        ops.freeze_panes(1, 0)
        ops.autofilter(0, 0, len(rows), 5)
        ops.set_column('A:A', 9)
        ops.set_column('B:E', 17)
        ops.set_column('D:D', 30)
        ops.set_column('F:F', 45)

        summary.write(0, 0, 'Сводка по выбранным операциям', bold)
        summary.write_row(1, 0, ['Месяц', 'Доходы, ₽', 'Расходы, ₽', 'Разница, ₽'], bold)
        summary.set_column('A:D', 17)
        for idx, (month, (income, expense)) in enumerate(sorted(months.items()), 2):
            summary.write_string(idx, 0, month)
            summary.write_row(idx, 1, [income/100, expense/100, (income-expense)/100], money)
        total_in = sum(v[0] for v in months.values())
        total_out = sum(v[1] for v in months.values())
        summary.write(len(months)+2, 0, 'Итого', bold)
        summary.write_row(len(months)+2, 1, [total_in/100, total_out/100, (total_in-total_out)/100], money)
        for comparison, color in (('>', '#006400'), ('<', '#B91C1C')):
            summary.conditional_format(2, 3, len(months)+2, 3, {
                'type': 'cell', 'criteria': comparison, 'value': 0,
                'format': book.add_format({'font_color': color}),
            })
        if months:
            chart = book.add_chart({'type': 'column'})
            for col in (1, 2):
                chart.add_series({'name': ['Сводка', 1, col], 'categories': ['Сводка', 2, 0, len(months)+1, 0],
                                  'values': ['Сводка', 2, col, len(months)+1, col]})
            chart.set_title({'name': 'Доходы и расходы по месяцам'})
            chart.set_y_axis({'name': '₽'})
            summary.insert_chart('F2', chart)

        cats.write_row(0, 0, ['Категория', 'Тип', 'Сумма, ₽'], bold)
        cats.set_column('A:A', 29)
        cats.set_column('B:C', 16)
        ordered = sorted(categories.items(), key=lambda item: (item[0][0], -item[1], item[0][1]))
        expenses = sum(kind == 'expense' for (kind, _), _cents in ordered)
        for idx, ((kind, name), cents) in enumerate(ordered, 1):
            cats.write_row(idx, 0, [name, LABELS[kind]])
            cats.write_number(idx, 2, cents/100, money)
        if expenses:
            chart = book.add_chart({'type': 'bar'})
            chart.add_series({'categories': ['По категориям', 1, 0, expenses, 0],
                              'values': ['По категориям', 1, 2, expenses, 2]})
            chart.set_title({'name': 'Расходы по категориям'})
            chart.set_legend({'none': True})
            chart.set_x_axis({'name': '₽'})
            cats.insert_chart('E2', chart)
        if analysis is not None:
            _analysis_sheets(book, analysis, money)
    out.seek(0)
    return out


def _analysis_sheets(book, analysis, money):
    header = book.add_format({'bold': True, 'font_color': '#FFFFFF', 'bg_color': '#20405A',
                              'text_wrap': True, 'valign': 'vcenter'})
    title = book.add_format({'bold': True, 'font_size': 15, 'font_color': '#20405A'})
    note = book.add_format({'font_color': '#405B70', 'text_wrap': True, 'valign': 'vcenter'})
    _comparison_sheet(book, analysis['comparison'], money, header, title, note)
    _anomaly_sheet(book, analysis['anomalies'], money, header, title, note)
    _forecast_sheet(book, analysis['forecast'], analysis['months'], money, header, title, note)


def _analysis_row(sheet, index, values, money_columns, money):
    for col, value in enumerate(values):
        if value is not None:
            if col in money_columns:
                sheet.write_number(index, col, value / 100, money)
            else:
                sheet.write(index, col, value)


def _comparison_sheet(book, result, money, header, title, note):
    sheet = book.add_worksheet('Сравнение')
    sheet.set_column('A:A', 30)
    sheet.set_column('B:J', 17)
    sheet.write(0, 0, 'Изменение расходов по категориям', title)
    if result['base'] is not None:
        sheet.write_row(1, 0, ['Базовый месяц', result['base']])
        sheet.write_row(2, 0, ['Сравниваемый месяц', result['comparison']])
        sheet.write(3, 0, 'Общее изменение, ₽')
        sheet.write_number(3, 1, result['delta_cents'] / 100, money)
        if result['base_partial'] or result['comparison_partial']:
            sheet.merge_range('A5:J5', 'Хотя бы один месяц неполный: показаны только выбранные операции.', note)
        elif not result['rows']:
            sheet.merge_range('A5:J5', 'В двух выбранных месяцах нет расходов.', note)
    else:
        sheet.merge_range('A5:J5', result['reason'], note)
    sheet.merge_range('A6:J6', result['explanation'], note)
    sheet.set_row(5, 37)
    sheet.set_row(7, 32)
    sheet.write_row(7, 0, ['Категория', 'База, ₽', 'Сравнение, ₽', 'Изменение, ₽',
                            'Покупки (база)', 'Покупки (сравнение)', 'Средний чек (база), ₽',
                            'Средний чек (сравнение), ₽', 'Эффект частоты, ₽',
                            'Эффект среднего чека, ₽'], header)
    fields = ('category', 'base_cents', 'comparison_cents', 'delta_cents', 'count_base', 'count_comparison',
              'avg_base_cents', 'avg_comparison_cents', 'count_effect_cents', 'amount_effect_cents')
    for index, row in enumerate(result['rows'], 8):
        _analysis_row(sheet, index, (row[field] for field in fields), {1, 2, 3, 6, 7, 8, 9}, money)
    sheet.freeze_panes(8, 1)
    if result['rows']:
        sheet.autofilter(7, 0, 7 + len(result['rows']), 9)
    if len(result['rows']) >= 2:
        chart = book.add_chart({'type': 'bar'})
        end = 7 + min(10, len(result['rows']))
        for col, period in ((1, 'base'), (2, 'comparison')):
            chart.add_series({'name': result[period], 'categories': [sheet.name, 8, 0, end, 0],
                              'values': [sheet.name, 8, col, end, col]})
        chart.set_title({'name': 'Категории с наибольшим изменением'})
        chart.set_x_axis({'name': '₽'})
        chart.set_y_axis({'reverse': True})
        sheet.insert_chart('L8', chart)


def _anomaly_sheet(book, flags, money, header, title, note):
    sheet = book.add_worksheet('Аномалии')
    sheet.set_column('A:B', 15)
    sheet.set_column('C:C', 28)
    sheet.set_column('D:I', 16)
    sheet.set_column('J:J', 42)
    sheet.write(0, 0, 'Нетипичные расходы', title)
    sheet.merge_range('A2:J2', f'Границы Q1 − 1,5 × IQR и Q3 + 1,5 × IQR рассчитаны отдельно '
                      f'для каждой категории с {ANOMALY_MIN_SAMPLES} и более расходами. '
                      'Отметка — повод проверить операцию; она остаётся в итогах и прогнозе.', note)
    sheet.set_row(1, 30)
    if not flags:
        sheet.merge_range('A3:J3', 'Выбросов не найдено или в каждой категории слишком мало операций.', note)
    sheet.set_row(4, 30)
    sheet.write_row(4, 0, ['ID', 'Дата', 'Категория', 'Сумма, ₽', 'Q1, ₽', 'Q3, ₽', 'Нижняя граница, ₽',
                            'Верхняя граница, ₽', 'Размер выборки', 'Комментарий'], header)
    thresholds = book.add_format({'num_format': '#,##0.00###'})
    for index, flag in enumerate(flags, 5):
        sheet.write_string(index, 0, str(flag['id']))
        sheet.write_row(index, 1, [flag['date'], flag['category']])
        sheet.write_number(index, 3, flag['amount_cents'] / 100, money)
        sheet.write_row(index, 4, [flag[field] / 100 for field in
                                   ('q1_cents', 'q3_cents', 'lower_cents', 'upper_cents')], thresholds)
        sheet.write_number(index, 8, flag['sample_count'])
        sheet.write_string(index, 9, flag['note'])
    sheet.freeze_panes(5, 3)
    if flags:
        sheet.autofilter(4, 0, 4 + len(flags), 9)


def _forecast_sheet(book, forecast, months, money, header, title, note):
    sheet = book.add_worksheet('Прогноз')
    sheet.set_column('A:A', 36)
    sheet.set_column('B:C', 20)
    sheet.set_column('D:D', 3)
    sheet.set_column('E:G', 17)
    sheet.write(0, 0, 'Прогноз месячных расходов', title)
    if forecast['next_month'] is not None:
        sheet.write_row(1, 0, ['Месяц после истории', forecast['next_month']])
    if forecast['prediction_cents'] is not None:
        sheet.write(2, 0, 'Прогноз, ₽')
        sheet.write_number(2, 1, forecast['prediction_cents'] / 100, money)
        sheet.write_row(3, 0, ['Модель', forecast['model_label']])
        validation = forecast['validation']
        sheet.merge_range('A5:G5', f"Проверок: {validation['count']} ({validation['first_test_month']} — "
                          f"{validation['last_test_month']}). Ниже — средняя абсолютная ошибка (MAE).", note)
    else:
        sheet.merge_range('A5:G5', forecast['reason'], note)
    sheet.merge_range('A6:G6', 'Проверка: каждая модель прогнозирует следующий месяц только по более ранним '
                      'полным месяцам. Ошибки сравниваются на одних и тех же месяцах. Неполные месяцы '
                      'исключены; нулевые внутри истории включены. Это оценка, а не гарантия.', note)
    sheet.set_row(5, 50)
    sheet.set_row(7, 31)
    sheet.write_row(7, 0, ['Модель', 'MAE, ₽'], header)
    for index, (model, label) in enumerate(MODEL_LABELS.items(), 8):
        _analysis_row(sheet, index, (label, forecast['scores'].get(model)), {1}, money)
    sheet.write_row(7, 4, ['Месяц', 'Расходы, ₽', 'Прогноз, ₽'], header)
    history = forecast['training_months']
    expenses = {row['month']: row['expense_cents'] for row in months}
    for index, month in enumerate(history, 8):
        sheet.write_string(index, 4, month)
        sheet.write_number(index, 5, expenses[month] / 100, money)
    if forecast['prediction_cents'] is not None:
        end = 8 + len(history)
        sheet.write_string(end, 4, forecast['next_month'])
        sheet.write_number(end, 6, forecast['prediction_cents'] / 100, money)
        chart = book.add_chart({'type': 'line'})
        chart.add_series({'name': [sheet.name, 7, 5], 'categories': [sheet.name, 8, 4, end, 4],
                          'values': [sheet.name, 8, 5, end, 5]})
        chart.add_series({'name': [sheet.name, 7, 6], 'categories': [sheet.name, 8, 4, end, 4],
                          'values': [sheet.name, 8, 6, end, 6], 'line': {'none': True},
                          'marker': {'type': 'diamond', 'size': 8}})
        chart.set_title({'name': 'Месячные расходы и прогноз'})
        chart.set_y_axis({'name': '₽', 'min': 0})
        sheet.insert_chart('I8', chart)
    sheet.freeze_panes(8, 0)
