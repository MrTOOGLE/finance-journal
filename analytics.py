"""Read-only analytics for the same selected ledger rows used in the export."""

from calendar import monthrange
from collections import defaultdict
from datetime import date
from fractions import Fraction

ANOMALY_MIN_SAMPLES = 8
MIN_TRAIN_MONTHS = 3
MIN_VALIDATION_FOLDS = 2
MODEL_LABELS = {
    'naive': 'Последний месяц',
    'moving_average_3': 'Среднее за три месяца',
    'linear_trend': 'Линейный тренд (МНК)',
}
EFFECT_EXPLANATION = (
    'Изменение расходов разделено на эффект частоты (число покупок) и эффект среднего чека. '
    'Эффект частоты: разница числа покупок × среднее из двух средних чеков, с округлением '
    'до копейки. Остаток относится к эффекту среднего чека. Для новой или исчезнувшей '
    'категории вся разница относится к частоте; среднего чека без покупок нет.'
)


def _month_number(month):
    return (int(month[:4]) - 1) * 12 + int(month[5:7]) - 1


def _month_label(number):
    year, month = divmod(number, 12)
    return f'{year + 1:04d}-{month + 1:02d}'


def _is_complete(month, start, end, today):
    year, number = map(int, month.split('-'))
    last = f'{month}-{monthrange(year, number)[1]:02d}'
    return (last < today and (start is None or start <= f'{month}-01')
            and (end is None or end >= last))


def _round_cents(number):
    """Round an exact amount to the nearest cent, ties away from zero."""
    return int(number + Fraction(1, 2)) if number >= 0 else -_round_cents(-number)


def _compare(expenses, covered, complete, base, comparison):
    result = dict(base=None, comparison=None, delta_cents=None, rows=[], base_partial=None,
                  comparison_partial=None, reason=None, explanation=EFFECT_EXPLANATION)
    manual = [month for month in (base, comparison) if month is not None]
    if any(month not in covered for month in manual):
        result['reason'] = 'Выбранный месяц вне наблюдаемого периода.'
        return result
    if not manual and len(complete) >= 2:
        base, comparison = complete[-2:]
    elif len(manual) == 1:
        if base is None:
            base = next((month for month in reversed(complete) if month < comparison), None)
        else:
            comparison = next((month for month in reversed(complete) if month > base), None)
    if base is None or comparison is None:
        result['reason'] = 'Недостаточно полных месяцев для сравнения. Можно указать два месяца вручную.'
        return result
    if base == comparison:
        result['reason'] = 'Для сравнения нужны два разных месяца.'
        return result

    complete_months = set(complete)
    base_expenses = expenses.get(base, {})
    comparison_expenses = expenses.get(comparison, {})
    for category_id in base_expenses.keys() | comparison_expenses.keys():
        base_total, base_count, base_name = base_expenses.get(category_id, (0, 0, ''))
        comp_total, comp_count, comp_name = comparison_expenses.get(category_id, (0, 0, ''))
        avg_base = Fraction(base_total, base_count) if base_count else None
        avg_comp = Fraction(comp_total, comp_count) if comp_count else None
        delta = comp_total - base_total
        frequency = (_round_cents((comp_count - base_count) * (avg_base + avg_comp) / 2)
                     if avg_base is not None and avg_comp is not None else delta)
        result['rows'].append(dict(
            category=comp_name or base_name, base_cents=base_total, comparison_cents=comp_total,
            delta_cents=delta, count_base=base_count, count_comparison=comp_count,
            avg_base_cents=_round_cents(avg_base) if avg_base is not None else None,
            avg_comparison_cents=_round_cents(avg_comp) if avg_comp is not None else None,
            count_effect_cents=frequency, amount_effect_cents=delta - frequency,
        ))
    result['rows'].sort(key=lambda row: (-abs(row['delta_cents']), row['category'].casefold()))
    result.update(base=base, comparison=comparison, base_partial=base not in complete_months,
                  comparison_partial=comparison not in complete_months,
                  delta_cents=sum(row['delta_cents'] for row in result['rows']))
    return result


def _json_number(number):
    return number.numerator if number.denominator == 1 else float(number)


def _quartile(sorted_amounts, numerator):
    index, remainder = divmod(numerator * (len(sorted_amounts) - 1), 4)
    return Fraction(sorted_amounts[index] * (4 - remainder) + sorted_amounts[index + 1] * remainder, 4)


def _anomalies(groups):
    flags = []
    for rows in groups.values():
        if len(rows) < ANOMALY_MIN_SAMPLES:
            continue
        amounts = sorted(row['cents'] for row in rows)
        q1, q3 = _quartile(amounts, 1), _quartile(amounts, 3)
        margin = Fraction(3, 2) * (q3 - q1)
        lower, upper = q1 - margin, q3 + margin
        for row in rows:
            if not lower <= row['cents'] <= upper:
                flags.append(dict(id=row['id'], date=row['spent_on'], category=row['category_name'],
                                  amount_cents=row['cents'], q1_cents=_json_number(q1), q3_cents=_json_number(q3),
                                  upper_cents=_json_number(upper), lower_cents=_json_number(lower),
                                  sample_count=len(rows), note=row['note']))
    return sorted(flags, key=lambda row: (row['date'], row['id']))


def _predictions(history, size, total, weighted):
    # Линейный тренд по прошлым месяцам, прогноз на следующий.
    sum_x = size * (size - 1) // 2
    sum_xx = size * (size - 1) * (2 * size - 1) // 6
    slope = Fraction(size * weighted - sum_x * total, size * sum_xx - sum_x * sum_x)
    trend = Fraction(total, size) + slope * Fraction(size + 1, 2)
    average = Fraction(sum(history[size - MIN_TRAIN_MONTHS:size]), MIN_TRAIN_MONTHS)
    return {'naive': history[size - 1], 'moving_average_3': _round_cents(average),
            'linear_trend': max(0, _round_cents(trend))}


def _forecast(totals, complete):
    validation = dict(method='expanding_window', metric='MAE', min_train_months=MIN_TRAIN_MONTHS,
                      min_folds=MIN_VALIDATION_FOLDS, count=0, first_test_month=None, last_test_month=None)
    result = dict(next_month=_month_label(_month_number(complete[-1]) + 1) if complete else None,
                  prediction_cents=None, model=None, model_label=None, scores={}, validation=validation,
                  reason=None, training_months=complete)
    minimum = MIN_TRAIN_MONTHS + MIN_VALIDATION_FOLDS
    if len(complete) < minimum:
        result['reason'] = f'Для прогноза нужно не менее {minimum} полных месяцев.'
        return result
    history = [totals.get(month, {}).get('expense_cents', 0) for month in complete]
    if not any(history):
        result['reason'] = 'В полных месяцах выбранного периода нет расходов для прогноза.'
        return result

    errors = dict.fromkeys(MODEL_LABELS, 0)
    total = weighted = 0
    for index, actual in enumerate(history):
        if index >= MIN_TRAIN_MONTHS:
            for model, prediction in _predictions(history, index, total, weighted).items():
                errors[model] += abs(prediction - actual)
        total += actual
        weighted += index * actual
    folds = len(complete) - MIN_TRAIN_MONTHS
    # При равной ошибке выбираем более простой метод.
    winner = min(errors, key=errors.__getitem__)
    result.update(prediction_cents=_predictions(history, len(history), total, weighted)[winner],
                  model=winner, model_label=MODEL_LABELS[winner],
                  scores={model: _json_number(Fraction(error, folds)) for model, error in errors.items()})
    validation.update(count=folds, first_test_month=complete[MIN_TRAIN_MONTHS], last_test_month=complete[-1])
    return result


def analyze(rows, *, start=None, end=None, base=None, comparison=None):
    """Return JSON-ready analytics; bounds are inclusive ISO dates, periods YYYY-MM.

    Kind/category filtering belongs to the caller. Only months between the first
    and last selected transactions are observable; inactive months inside that
    span are zero. Automatic comparisons and forecasts exclude the current and
    future months and any month clipped by explicit bounds.
    """
    totals = {}
    expenses = defaultdict(dict)
    expense_groups = defaultdict(list)
    for row in rows:
        day = row['spent_on']
        if (start is not None and day < start) or (end is not None and day > end):
            continue
        month = day[:7]
        summary = totals.setdefault(month, dict(income_cents=0, expense_cents=0, count=0))
        summary[row['kind'] + '_cents'] += row['cents']
        summary['count'] += 1
        if row['kind'] == 'expense':
            expense_groups[row['category_id']].append(row)
            category = expenses[month].setdefault(row['category_id'], [0, 0, row['category_name']])
            category[0] += row['cents']
            category[1] += 1
    months = []
    complete = []
    today = date.today().isoformat()
    if totals:
        for number in range(_month_number(min(totals)), _month_number(max(totals)) + 1):
            month = _month_label(number)
            months.append({'month': month, **totals.get(month, dict(income_cents=0, expense_cents=0, count=0))})
            if _is_complete(month, start, end, today):
                complete.append(month)
    return {'months': months,
            'comparison': _compare(expenses, {row['month'] for row in months}, complete, base, comparison),
            'anomalies': _anomalies(expense_groups), 'forecast': _forecast(totals, complete)}
