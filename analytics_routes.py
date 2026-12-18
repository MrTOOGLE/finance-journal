from flask import abort, request, send_file

LIMIT = 5000
EXCEL_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def register_analytics(app, db, params_from_request, iso_date, tx_select, tx_filter):
    from analytics import analyze
    from report import workbook

    def select_and_analyze():
        params = params_from_request(allow_comparison=True)
        base = request.args.get('base')
        comparison = request.args.get('comparison')
        if base is not None or comparison is not None:
            if not base or not comparison:
                abort(400, 'Укажите оба месяца сравнения или оставьте оба поля пустыми.')
            iso_date(base + '-01')
            iso_date(comparison + '-01')
            if base >= comparison:
                abort(400, 'Базовый месяц должен быть раньше месяца сравнения.')
        rows = db().execute(tx_select + tx_filter + ' LIMIT ?', (*params, LIMIT + 1)).fetchall()
        if len(rows) > LIMIT:
            abort(413, 'Анализ и Excel ограничены 5000 операциями. Выберите более короткий период.')
        result = analyze(rows, start=request.args.get('from'), end=request.args.get('to'),
                         base=base, comparison=comparison)
        return rows, result

    @app.get('/api/analytics')
    def analytics_api():
        _, result = select_and_analyze()
        return result

    @app.get('/api/reports/excel')
    def excel_report():
        rows, result = select_and_analyze()
        return send_file(workbook(rows, analysis=result), download_name='finance-report.xlsx',
                         as_attachment=True, mimetype=EXCEL_MIME)
