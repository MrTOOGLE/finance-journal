from collections import OrderedDict
from datetime import timedelta
from re import fullmatch
from secrets import compare_digest, token_urlsafe
from threading import Lock
from time import monotonic

from flask import abort, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash


def install_auth(app, config):
    password_hash = config.get('password_hash', '')
    session_key = config.get('session_key', '')
    if not fullmatch(r'scrypt:32768:8:1\$[A-Za-z0-9]{16}\$[a-f0-9]{128}', password_hash) or not fullmatch(r'[a-f0-9]{64}', session_key):
        raise ValueError('Invalid finance authentication configuration')
    app.config.update(SECRET_KEY=bytes.fromhex(session_key), SESSION_COOKIE_NAME='finance_course_session',
                      SESSION_COOKIE_SAMESITE='Strict', SESSION_COOKIE_HTTPONLY=True,
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8), SESSION_REFRESH_EACH_REQUEST=False)
    attempts = OrderedDict()
    lock = Lock()  # One scrypt verification at a time; bound memory with two Gunicorn threads.

    @app.before_request
    def require_login():
        if request.endpoint in {'login', 'static', 'health'} or session.get('authorized') is True:
            return None
        if request.path.startswith('/api/'):
            abort(401, 'Сначала войдите на сайт.')
        return redirect(url_for('login'))

    def verify_csrf():
        token = request.form.get('csrf', '')
        expected = session.get('csrf')
        if not expected or not token.isascii() or not compare_digest(expected, token):
            abort(403, 'Обновите страницу и повторите действие.')

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method in ('GET', 'HEAD'):
            if session.get('authorized') is True:
                return redirect(url_for('index'))
            if 'csrf' not in session:
                session['csrf'] = token_urlsafe(24)
            return render_template('login.html')
        verify_csrf()
        password = request.form.get('password', '')
        addr = request.remote_addr or ''
        if not lock.acquire(blocking=False):
            return render_template('login.html', error='Повторите через секунду.'), 429, {'Retry-After': '1'}
        try:
            now = monotonic()
            while attempts and next(iter(attempts.values()))[0] <= now - 300:
                attempts.popitem(last=False)
            if addr not in attempts and len(attempts) >= 1024:
                return render_template('login.html', error='Слишком много попыток. Попробуйте позже.'), 429, {'Retry-After': '300'}
            since, count = attempts.get(addr, (now, 0))
            if count >= 6:
                return render_template('login.html', error='Слишком много попыток. Попробуйте позже.'), 429, {'Retry-After': str(max(1, int(301 + since - now)))}
            if not (0 < len(password) <= 128 and check_password_hash(password_hash, password)):
                attempts[addr] = since, count + 1
                return render_template('login.html', error='Неверный пароль.'), 401
            attempts.pop(addr, None)
        finally:
            lock.release()
        session.clear()
        session.permanent = True
        session.update(authorized=True, csrf=token_urlsafe(24))
        return redirect(url_for('index'), code=303)

    @app.post('/logout')
    def logout():
        verify_csrf()
        session.clear()
        return redirect(url_for('login'), code=303)
