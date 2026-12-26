"""Station isolation and additive migration for the original announcement app.

Keeps the original speech, voices, playback and remote TTS protocols intact.
All station authorization is checked on the server. Audio synthesis workers
are trusted shared infrastructure; playback stays in each browser.
"""
from contextlib import contextmanager
from datetime import date
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
import csv
import io
import json
import re
import secrets
import time

from flask import (abort, flash, g, has_request_context, jsonify, redirect,
                   render_template_string, request, send_file, session,
                   url_for as flask_url_for)


# Platform 4 for scheduled trains is available at the two added stations.
PLATFORM_RULES = {
    2: {'outbound': '3', 'inbound': '4'},  # Khlong Preng
    3: {'outbound': '3', 'inbound': '4'},  # Khlong Luang Phaeng
}
# Passing announcements offer platforms 1 through 6 at every station.
PASSING_PLATFORMS = tuple(str(number) for number in range(1, 7))


def default_platform_for_train(station_number, train_number):
    digits = re.sub(r'\D', '', str(train_number or ''))
    if not digits:
        return ''
    even = int(digits) % 2 == 0
    if station_number == 1:
        return '3' if even else '2'
    if station_number in PLATFORM_RULES:
        return '4' if even else '3'
    return ''


def install(app, a):
    if app.extensions.get('multi_station'):
        return
    seed = json.loads((Path(__file__).parent / 'station_seed.json').read_text(encoding='utf-8'))
    postgres = a['USE_POSTGRES']
    raw_db = a['get_db']

    @contextmanager
    def db():
        # SQLite's connection context commits but does not close the connection.
        conn = raw_db()
        try:
            with conn as opened:
                yield opened
        finally:
            if not postgres:
                conn.close()

    a['get_db'] = db

    def columns(conn, table):
        if postgres:
            return {r['column_name'] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?", (table,)).fetchall()}
        return {r['name'] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()}

    def migrate():
        with db() as conn:
            if postgres:
                conn.execute('SELECT pg_advisory_xact_lock(1137317903)')
            else:
                conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS stations (
                id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
                name_th TEXT NOT NULL, name_en TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS station_migrations (
                key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)''')
            for st in seed['stations']:
                conn.execute('''INSERT INTO stations(id,code,name_th,name_en) VALUES(?,?,?,?)
                    ON CONFLICT(id) DO NOTHING''', (st['id'], st['code'], st['name_th'], st['name_en']))
            for table in ('users', 'schedule_versions', 'announcement_history'):
                if 'station_id' not in columns(conn, table):
                    reference = ' REFERENCES stations(id)' if postgres else ''
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN station_id INTEGER NOT NULL DEFAULT 1' + reference)
            for name, definition in (
                ('arrival_hhmm', "TEXT NOT NULL DEFAULT ''"),
                ('departure_hhmm', "TEXT NOT NULL DEFAULT ''"),
                ('dwell_minutes', 'INTEGER'),
                ('train_type', "TEXT NOT NULL DEFAULT ''"),
                ('observed_platform', "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in columns(conn, 'trains'):
                    conn.execute(f'ALTER TABLE trains ADD COLUMN {name} {definition}')
            conn.execute('''CREATE TABLE IF NOT EXISTS station_audio_access (
                station_id INTEGER NOT NULL REFERENCES stations(id), filename TEXT NOT NULL,
                PRIMARY KEY(station_id,filename))''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_versions_station_date ON schedule_versions(station_id,status,effective_date)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_history_station_date ON announcement_history(station_id,started_at)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_users_station ON users(station_id)')
            key = 'multi_station_v1_seed'
            if not conn.execute('SELECT key FROM station_migrations WHERE key=?', (key,)).fetchone():
                # Existing rows retain station 1 and their original time semantics.
                # Historical complete audio belongs to the original station.
                tts_tables = columns(conn, 'station_tts_jobs')
                if tts_tables:
                    conn.execute('''INSERT INTO station_audio_access(station_id,filename)
                        SELECT 1,filename FROM station_tts_jobs WHERE state='complete'
                        ON CONFLICT(station_id,filename) DO NOTHING''')
                for sid, rows in seed['schedules'].items():
                    sid = int(sid)
                    st = seed['stations'][sid - 1]
                    cursor = conn.execute('''INSERT INTO schedule_versions
                        (name,effective_date,status,created_at,created_by,station_id) VALUES(?,?,?,?,?,?)''',
                        (f"ตาราง{st['name_th']} — รอตรวจวันเดินรถ", '2026-11-30', 'draft', a['now_iso'](), None, sid))
                    for row in rows:
                        insert_train(conn, cursor.lastrowid, row)
                conn.execute('INSERT INTO station_migrations(key,applied_at) VALUES(?,?)', (key, a['now_iso']()))

            # Upgrade installations of the first ZIP as well as fresh installs.
            # Fill empty draft fields only; keep staff edits and published versions.
            stop_key = 'multi_station_next_stops_20261130_v2'
            if not conn.execute('SELECT key FROM station_migrations WHERE key=?', (stop_key,)).fetchone():
                for sid, rows in seed['schedules'].items():
                    sid = int(sid)
                    for row in rows:
                        if not row.get('next_station'):
                            continue
                        conn.execute('''UPDATE trains SET next_station=?,updated_at=?
                            WHERE num=? AND TRIM(COALESCE(next_station,''))=''
                            AND version_id IN (SELECT id FROM schedule_versions
                                               WHERE station_id=? AND status='draft')''',
                            (row['next_station'], a['now_iso'](), row['num'], sid))
                    name = seed['stations'][sid - 1]['name_th']
                    conn.execute('''UPDATE schedule_versions SET name=?
                        WHERE station_id=? AND status='draft' AND name=?''',
                        (f'ตาราง{name} — รอตรวจวันเดินรถ', sid, f'ตาราง{name} — รอตรวจวันเดินรถและสถานีถัดไป'))
                conn.execute('INSERT INTO station_migrations(key,applied_at) VALUES(?,?)', (stop_key, a['now_iso']()))

    def hhmm(value, optional=False):
        if isinstance(value, (float, int)) and 0 <= value < 1:
            minutes = round(value * 1440) % 1440
            value = f'{minutes // 60:02d}:{minutes % 60:02d}'
        if hasattr(value, 'strftime'):
            value = value.strftime('%H:%M')
        value = str(value or '').strip()
        if optional and not value:
            return ''
        if not re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', value):
            raise ValueError('เวลาต้องเป็น HH:MM เช่น 05:39')
        h, m = value.split(':')
        return f'{int(h):02d}:{m}'

    def normalized_train(form):
        r = {k: str(form.get(k) or '').strip() for k in
             ('num', 'origin', 'dest', 'direction', 'next_station', 'service_pattern',
              'service_dates', 'train_type', 'observed_platform')}
        if not all(r[k] for k in ('num', 'origin', 'dest')):
            raise ValueError('กรุณาระบุเลขขบวน ต้นทาง และปลายทาง')
        r['service_pattern'] = r['service_pattern'] or 'daily'
        if r['direction'] not in a['DIRECTION_LABELS'] or r['service_pattern'] not in a['SERVICE_LABELS']:
            raise ValueError('ทิศทางหรือรูปแบบวันไม่ถูกต้อง')
        r['arrival_hhmm'] = hhmm(form.get('arrival_hhmm'), optional=True)
        r['departure_hhmm'] = hhmm(form.get('departure_hhmm'), optional=True)
        if bool(r['arrival_hhmm']) != bool(r['departure_hhmm']):
            raise ValueError('กรุณาระบุทั้งเวลาถึงและเวลาออก หรือใช้เวลาเดิมอย่างเดียว')
        r['time_hhmm'] = r['departure_hhmm'] or hhmm(form.get('time_hhmm'))
        r['dwell_minutes'] = None
        if r['arrival_hhmm']:
            def minute(t):
                return int(t[:2]) * 60 + int(t[3:])
            r['dwell_minutes'] = (minute(r['departure_hhmm']) - minute(r['arrival_hhmm'])) % 1440
            if r['dwell_minutes'] > 720:
                raise ValueError('เวลาออกอยู่ก่อนเวลาถึง กรุณาตรวจสอบ')
        r['service_dates'] = a['normalize_date_list'](r['service_dates'])
        if r['service_pattern'] in {'holiday', 'custom'} and not r['service_dates']:
            raise ValueError('กรุณาระบุวันที่เดินรถสำหรับรูปแบบวันที่เลือก')
        r['enabled'] = a['parse_bool'](form.get('enabled'), default=False)
        return r

    train_columns = ('direction', 'num', 'label', 'origin', 'dest', 'time_hhmm', 'time_spoken',
                     'next_station', 'service_pattern', 'service_dates', 'enabled',
                     'arrival_hhmm', 'departure_hhmm', 'dwell_minutes', 'train_type', 'observed_platform')

    def train_values(row):
        r = dict(row)
        r['time_hhmm'] = r.get('departure_hhmm') or r.get('time_hhmm')
        r['label'] = a['build_train_label'](r['num'], r['time_hhmm'], r['origin'], r['dest'])
        r['time_spoken'] = a['spoken_time_from_hhmm'](r['time_hhmm'])
        return tuple(r.get(k) for k in train_columns)

    def insert_train(conn, version_id, row):
        conn.execute(f"INSERT INTO trains(version_id,{','.join(train_columns)},created_at,updated_at) VALUES({','.join('?' for _ in range(len(train_columns)+3))})",
                     (version_id,) + train_values(row) + (a['now_iso'](), a['now_iso']()))

    # Provide the cache metadata table even when running the original direct-TTS mode.
    a['init_station_tts_database']()
    migrate()
    patch_templates(a)
    original_store = a['_store_session_user']

    def store_user(user):
        profile = original_store(user)
        profile['station_id'] = int(user['station_id'])
        session['user_profile'] = profile
        g._current_user = profile
        return profile

    def current_user():
        if hasattr(g, '_current_user'):
            return g._current_user
        uid = session.get('user_id')
        if not uid:
            g._current_user = None
            return None
        # Recheck membership on every request so a reassigned/disabled account
        # cannot continue using an older station through its session cookie.
        with db() as conn:
            row = conn.execute('SELECT id,username,display_name,role,active,station_id FROM users WHERE id=?', (uid,)).fetchone()
        if not row or not row['active']:
            session.clear()
            g._current_user = None
            return None
        return store_user(row)

    a['_store_session_user'] = store_user
    a['get_current_user'] = current_user

    def station():
        if not hasattr(g, 'station'):
            raise RuntimeError('Station context is unavailable')
        return g.station

    def station_id():
        return station()['id']

    def platform_options():
        return ['1', '2', '3', '4'] if station_id() in PLATFORM_RULES else ['1', '2', '3']

    def pass_platform_options():
        return list(PASSING_PLATFORMS)

    a['current_station'] = station

    def scoped_url(endpoint, **kwargs):
        if has_request_context() and hasattr(g, 'station') and endpoint not in {'login', 'logout', 'static'}:
            kwargs.setdefault('station_id', station_id())
        return flask_url_for(endpoint, **kwargs)

    a['url_for'] = scoped_url

    def csrf_token():
        if 'station_csrf' not in session:
            session['station_csrf'] = secrets.token_urlsafe(32)
        return session['station_csrf']

    @app.before_request
    def bind_station():
        if request.endpoint in {'static', 'login', 'logout', 'station_agent_next_job', 'station_agent_submit_result'}:
            return
        user = current_user()
        if not user:
            return
        supplied = [request.headers.get('X-Station-ID'), request.args.get('station_id'), request.form.get('_station_scope')]
        supplied = [v for v in supplied if v not in (None, '')]
        if len(set(supplied)) > 1:
            abort(400, 'Station context mismatch')
        try:
            sid = int(supplied[0]) if supplied else int(user['station_id'])
        except (ValueError, TypeError):
            abort(400, 'Invalid station ID')
        if user['role'] != 'admin' and sid != int(user['station_id']):
            abort(403)
        with db() as conn:
            row = conn.execute('SELECT * FROM stations WHERE id=? AND active=1', (sid,)).fetchone()
        if row is None:
            abort(404)
        g.station = dict(row)
        if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'}:
            # Bind each API request to its originating tab, even for central admins.
            if request.is_json and not supplied:
                abort(400, 'Station context is required')
            token = request.headers.get('X-CSRF-Token') or request.form.get('_csrf_token', '')
            expected = session.get('station_csrf', '')
            if not expected or not secrets.compare_digest(token, expected):
                abort(400, 'Please reload this page before submitting')

    @app.context_processor
    def station_context():
        context = {'url_for': scoped_url, 'csrf_token': csrf_token}
        if hasattr(g, 'station'):
            context['station'] = station()
            context['station_options'] = seed['stations']
            context['platform_options'] = platform_options()
            context['pass_platform_options'] = pass_platform_options()
        return context

    @app.after_request
    def bind_response(response):
        if not hasattr(g, 'station'):
            return response
        if response.mimetype == 'text/html' and response.status_code == 200:
            html = response.get_data(as_text=True)
            context = dict(station(), csrf=csrf_token(), platforms=platform_options(),
                           pass_platforms=pass_platform_options())
            banner = render_template_string(BANNER, current_user=current_user())
            script = CONTEXT_SCRIPT.replace('__CONTEXT__', json.dumps(context, ensure_ascii=True).replace('<', '\\u003c'))
            html = html.replace('<head>', '<head>' + script, 1)
            html = re.sub(r'(<body\b[^>]*>)', lambda m: m.group(1) + banner, html, count=1)
            hidden = (f'<input type="hidden" name="_station_scope" value="{station_id()}">'
                      f'<input type="hidden" name="_csrf_token" value="{context["csrf"]}">')
            def form_context(match):
                tag = match.group(1)
                if 'station-switch-form' in tag:
                    return tag
                if re.search(r'method\s*=\s*[\'"]?post', tag, re.I):
                    return tag + hidden
                return tag + f'<input type="hidden" name="station_id" value="{station_id()}">'
            html = re.sub(r'(<form\b[^>]*>)', form_context, html)
            response.set_data(html)
            response.headers['Cache-Control'] = 'private, no-store'
        elif response.is_json and request.endpoint in {'announce', 'test_station_voice', 'station_tts_check_status'}:
            data = response.get_json()
            def bound_audio(url):
                parts = urlsplit(url)
                query = dict(parse_qsl(parts.query))
                query['station_id'] = str(station_id())
                return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
            if data.get('audio_url'):
                data['audio_url'] = bound_audio(data['audio_url'])
            if data.get('audio_urls'):
                data['audio_urls'] = [bound_audio(u) for u in data['audio_urls']]
            data['station_id'] = station_id()
            response.set_data(app.json.dumps(data))
        return response

    def version_for_date(target_date=None, conn=None):
        target_date = target_date or a['now_bangkok']().date()
        def read(c):
            # Future versions and drafts never become active before their date.
            row = c.execute('''SELECT * FROM schedule_versions WHERE station_id=?
                AND status='published' AND effective_date<=? ORDER BY effective_date DESC,id DESC LIMIT 1''',
                (station_id(), target_date.isoformat())).fetchone()
            return dict(row) if row else None
        if conn is not None:
            return read(conn)
        with db() as c:
            return read(c)

    def train_lists(target_date=None):
        target_date = target_date or a['now_bangkok']().date()
        # One read joins version metadata with its train rows. Avoid a process cache
        # returning an old publication to a different Gunicorn worker or station.
        with db() as conn:
            version = version_for_date(target_date, conn)
            rows = conn.execute('SELECT * FROM trains WHERE version_id=? AND enabled=1 ORDER BY direction,time_hhmm,num',
                                (version['id'],)).fetchall() if version else []
        inbound, outbound = [], []
        for row in rows:
            if not a['train_operates_on'](row, target_date):
                continue
            item = {k: row[k] for k in ('num', 'origin', 'dest', 'train_type')}
            item['platform'] = default_platform_for_train(station_id(), row['num'])
            arrive, depart = row['arrival_hhmm'], row['departure_hhmm']
            item.update(label=row['label'], time=row['time_spoken'], next=row['next_station'],
                        arrival_hhmm=arrive, departure_hhmm=depart,
                        arrival_time=a['spoken_time_from_hhmm'](arrive) if arrive else '',
                        departure_time=a['spoken_time_from_hhmm'](depart) if depart else row['time_spoken'])
            if arrive:
                item['label'] = f"{row['num']} (ถึง {arrive} / ออก {depart}) {row['origin']} - {row['dest']}"
            (inbound if row['direction'] == 'inbound' else outbound).append(item)
        return inbound, outbound, {r['label']: r for r in inbound + outbound}, version

    a['version_for_date'] = version_for_date
    a['get_active_train_lists'] = train_lists

    def require_version(conn, version_id):
        row = conn.execute('SELECT * FROM schedule_versions WHERE id=? AND station_id=?', (version_id, station_id())).fetchone()
        if not row:
            abort(404)
        return row

    def require_train(conn, train_id, version_id=None):
        row = conn.execute('''SELECT t.* FROM trains t JOIN schedule_versions v ON v.id=t.version_id
            WHERE t.id=? AND v.station_id=?''', (train_id, station_id())).fetchone()
        if not row or (version_id and int(row['version_id']) != int(version_id)):
            abort(404)
        return row

    def save_train_record(form):
        r = normalized_train(form)
        vid = int(form.get('version_id') or 0)
        tid = int(form.get('train_id') or 0)
        with db() as conn:
            version = require_version(conn, vid)
            if tid:
                require_train(conn, tid, vid)
            if version['status'] == 'published' and r['enabled'] and not r['next_station']:
                raise ValueError('ตารางที่ประกาศใช้ต้องระบุสถานีถัดไปของขบวนที่เปิดใช้งาน')
            if tid:
                conn.execute(f"UPDATE trains SET {','.join(k+'=?' for k in train_columns)},updated_at=? WHERE id=?",
                             train_values(r) + (a['now_iso'](), tid))
            else:
                insert_train(conn, vid, r)

    a['save_train_record'] = save_train_record

    def import_schedule_file(file, vid):
        with db() as conn:
            require_version(conn, vid)
        name = (file.filename or '').lower()
        if name.endswith('.csv'):
            content = file.read()
            for encoding in ('utf-8-sig', 'cp874'):
                try:
                    rows = list(csv.DictReader(io.StringIO(content.decode(encoding))))
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raise ValueError('อ่านไฟล์ CSV ไม่ได้')
        elif name.endswith('.xlsx'):
            from openpyxl import load_workbook
            workbook = load_workbook(file, read_only=True, data_only=True)
            try:
                iterator = workbook.active.iter_rows(values_only=True)
                header = [str(v or '').strip() for v in next(iterator, [])]
                rows = [dict(zip(header, values)) for values in iterator if any(v is not None for v in values)]
            finally:
                workbook.close()
        else:
            raise ValueError('รองรับ .csv และ .xlsx')
        done, errors = 0, []
        for number, raw in enumerate(rows, 2):
            try:
                r = a['canonical_import_row'](raw)
                for key, aliases in {
                    'arrival_hhmm': ('arrival_hhmm', 'เวลาถึง'),
                    'departure_hhmm': ('departure_hhmm', 'เวลาออก'),
                    'train_type': ('train_type', 'ประเภทรถ'),
                    'observed_platform': ('observed_platform',),
                }.items():
                    val = next((raw[k] for k in aliases if k in raw), '')
                    r[key] = hhmm(val, optional=True) if key.endswith('hhmm') else str(val or '')
                r.update(version_id=vid, enabled='1' if r['enabled'] else '0')
                save_train_record(r)
                done += 1
            except (ValueError, *a['DB_INTEGRITY_ERRORS']) as exc:
                errors.append(f'แถว {number}: {exc}')
        return done, errors

    a['import_schedule_file'] = import_schedule_file

    def save_train():
        vid = request.form.get('version_id', type=int)
        try:
            save_train_record(request.form)
            a['invalidate_train_cache']()
            flash('บันทึกขบวนแล้ว')
        except (ValueError, *a['DB_INTEGRITY_ERRORS']) as exc:
            flash(str(exc))
        return redirect(scoped_url('admin_schedules', version=vid))

    def import_schedule():
        vid = request.form.get('version_id', type=int)
        upload = request.files.get('file')
        try:
            if not vid or not upload:
                raise ValueError('กรุณาเลือกตารางและไฟล์')
            count, skipped = import_schedule_file(upload, vid)
            a['invalidate_train_cache']()
            flash(f'นำเข้าสำเร็จ {count} ขบวน' + (' · ' + ' | '.join(skipped[:5]) if skipped else ''))
        except ValueError as exc:
            flash(str(exc))
        return redirect(scoped_url('admin_schedules', version=vid))

    app.view_functions['save_train'] = a['roles_required']('admin')(save_train)
    app.view_functions['import_schedule'] = a['roles_required']('admin')(import_schedule)

    def admin_schedules():
        with db() as conn:
            versions = [dict(r) for r in conn.execute('SELECT * FROM schedule_versions WHERE station_id=? ORDER BY effective_date DESC,id DESC', (station_id(),)).fetchall()]
            vid = request.args.get('version', type=int) or (versions[0]['id'] if versions else None)
            selected = dict(require_version(conn, vid)) if vid else None
            trains = [dict(r) for r in conn.execute('SELECT * FROM trains WHERE version_id=? ORDER BY direction,time_hhmm,num', (vid,)).fetchall()] if vid else []
            tid = request.args.get('edit', type=int)
            edit = dict(require_train(conn, tid, vid)) if tid else None
        return render_template_string(a['ADMIN_SCHEDULE_HTML'], management_css=a['MANAGEMENT_CSS'],
            versions=versions, selected_version=selected, trains=trains, edit_train=edit,
            service_labels=a['SERVICE_LABELS'], direction_labels=a['DIRECTION_LABELS'], today=a['now_bangkok']().date().isoformat())

    def create_version():
        name = request.form.get('name', '').strip()
        effective = request.form.get('effective_date', '')
        try:
            date.fromisoformat(effective)
            if not name:
                raise ValueError('กรุณาระบุชื่อตาราง')
            # All new versions start as drafts, so copied or imported rows can be checked.
            with db() as conn:
                copy = request.form.get('copy_from', type=int)
                if copy:
                    require_version(conn, copy)
                cursor = conn.execute('''INSERT INTO schedule_versions(name,effective_date,status,created_at,created_by,station_id)
                    VALUES(?,?,'draft',?,?,?)''', (name, effective, a['now_iso'](), current_user()['id'], station_id()))
                vid = cursor.lastrowid
                if copy:
                    for row in conn.execute('SELECT * FROM trains WHERE version_id=?', (copy,)).fetchall():
                        insert_train(conn, vid, dict(row))
            flash('สร้างฉบับร่างแล้ว กรุณาตรวจสอบก่อนประกาศใช้')
            return redirect(scoped_url('admin_schedules', version=vid))
        except ValueError as exc:
            flash(str(exc))
            return redirect(scoped_url('admin_schedules'))

    def update_version(version_id):
        name = request.form.get('name', '').strip()
        effective = request.form.get('effective_date', '')
        status = request.form.get('status')
        try:
            date.fromisoformat(effective)
            if not name or status not in {'draft', 'published'}:
                raise ValueError('ข้อมูลตารางไม่ถูกต้อง')
            with db() as conn:
                previous = require_version(conn, version_id)
                if status == 'published':
                    rows = conn.execute('SELECT * FROM trains WHERE version_id=? AND enabled=1', (version_id,)).fetchall()
                    if not rows:
                        raise ValueError('ตารางนี้ยังไม่มีขบวนที่เปิดใช้งาน')
                    missing = [r['num'] for r in rows if not r['next_station'].strip()]
                    if missing:
                        raise ValueError('ยังไม่มีสถานีถัดไปของขบวน: ' + ', '.join(missing))
                    if previous['status'] != 'published' and request.form.get('confirm_review') != '1':
                        raise ValueError('กรุณายืนยันว่าตรวจวันเดินรถ เวลา และสถานีถัดไปแล้ว')
                conn.execute('UPDATE schedule_versions SET name=?,effective_date=?,status=? WHERE id=? AND station_id=?',
                             (name, effective, status, version_id, station_id()))
            a['invalidate_train_cache']()
            flash('บันทึกตารางแล้ว')
        except ValueError as exc:
            flash(str(exc))
        return redirect(scoped_url('admin_schedules', version=version_id))

    def train_action(train_id, delete=False):
        with db() as conn:
            row = require_train(conn, train_id, request.form.get('version_id', type=int))
            if delete:
                conn.execute('DELETE FROM trains WHERE id=?', (train_id,))
            else:
                version = require_version(conn, row['version_id'])
                if not row['enabled'] and version['status'] == 'published' and not row['next_station'].strip():
                    flash('กรุณาระบุสถานีถัดไปก่อนเปิดใช้งานขบวนในตารางที่ประกาศใช้')
                    return redirect(scoped_url('admin_schedules', version=row['version_id']))
                conn.execute('UPDATE trains SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END,updated_at=? WHERE id=?',
                             (a['now_iso'](), train_id))
        a['invalidate_train_cache']()
        return redirect(scoped_url('admin_schedules', version=row['version_id']))

    for endpoint, fn in {
        'admin_schedules': admin_schedules,
        'create_schedule_version': create_version,
        'update_schedule_version': update_version,
        'toggle_train': lambda train_id: train_action(train_id),
        'delete_train': lambda train_id: train_action(train_id, True),
    }.items():
        app.view_functions[endpoint] = a['roles_required']('admin')(fn)

    def admin_users():
        with db() as conn:
            users = [dict(r) for r in conn.execute('SELECT * FROM users ORDER BY active DESC,role,username').fetchall()]
        return render_template_string(a['USERS_HTML'], management_css=a['MANAGEMENT_CSS'], users=users, role_labels=a['ROLE_LABELS'])

    def user_station():
        sid = request.form.get('assigned_station_id', type=int)
        with db() as conn:
            if not conn.execute('SELECT id FROM stations WHERE id=? AND active=1', (sid,)).fetchone():
                raise ValueError('กรุณาเลือกสถานีประจำบัญชี')
        return sid

    def create_user():
        try:
            sid = user_station()
        except ValueError as exc:
            flash(str(exc)); return redirect(scoped_url('admin_users'))
        # Atomic create including membership; no transient station-1 assignment.
        username = request.form.get('username', '').strip()
        display = request.form.get('display_name', '').strip()
        role = request.form.get('role')
        password = request.form.get('password', '')
        try:
            if not username or not display or role not in a['ROLE_LABELS'] or len(password) < 6:
                raise ValueError('กรอกข้อมูลให้ครบ และรหัสผ่านอย่างน้อย 6 ตัว')
            with db() as conn:
                conn.execute('''INSERT INTO users(username,password_hash,display_name,role,active,created_at,station_id)
                    VALUES(?,?,?,?,1,?,?)''', (username, a['generate_password_hash'](password), display, role, a['now_iso'](), sid))
            flash('เพิ่มบัญชีและกำหนดสถานีแล้ว')
        except (ValueError, *a['DB_INTEGRITY_ERRORS']) as exc:
            flash('ชื่อผู้ใช้นี้มีอยู่แล้ว' if not isinstance(exc, ValueError) else str(exc))
        return redirect(scoped_url('admin_users'))

    def update_user(user_id):
        try:
            sid = user_station()
            current = current_user()
            display = request.form.get('display_name', '').strip()
            role = request.form.get('role')
            password = request.form.get('password', '')
            active = int(bool(request.form.get('active')))
            if not display or role not in a['ROLE_LABELS']:
                raise ValueError('ข้อมูลไม่ถูกต้อง')
            if password and len(password) < 6:
                raise ValueError('รหัสผ่านอย่างน้อย 6 ตัว')
            if current['id'] == user_id and not active:
                raise ValueError('ไม่สามารถปิดบัญชีที่กำลังใช้งาน')
            with db() as conn:
                existing = conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
                if not existing:
                    abort(404)
                if existing['role'] == 'admin' and (role != 'admin' or not active):
                    if conn.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0] <= 1:
                        raise ValueError('ต้องมีผู้ดูแลส่วนกลางที่เปิดใช้งานอย่างน้อย 1 บัญชี')
                conn.execute('UPDATE users SET display_name=?,role=?,active=?,station_id=? WHERE id=?',
                             (display, role, active, sid, user_id))
                if password:
                    conn.execute('UPDATE users SET password_hash=? WHERE id=?', (a['generate_password_hash'](password), user_id))
                row = conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            if current['id'] == user_id:
                store_user(row)
            flash('บันทึกบัญชีและสถานีแล้ว')
        except ValueError as exc:
            flash(str(exc))
        return redirect(scoped_url('admin_users'))

    a['ROLE_LABELS']['admin'] = 'ผู้ดูแลส่วนกลาง (ทุกสถานี)'
    for endpoint, fn in {'admin_users': admin_users, 'create_user': create_user, 'update_user': update_user}.items():
        app.view_functions[endpoint] = a['roles_required']('admin')(fn)

    original_event = a['add_history_event']

    def insert_history(payload, user):
        # Set the station inside the original INSERT transaction by a new implementation.
        numbers = [str(payload.get(k) or '').strip() for k in ('num', 'num_2', 'num_3')]
        number = ', '.join(n for n in numbers if n) if int(payload.get('tab_index', -1)) in {13, 14} else numbers[0]
        with db() as conn:
            cursor = conn.execute('''INSERT INTO announcement_history(started_at,user_id,username,train_num,announcement_type,
                announce_mode,voice,platform,message,pause_times,station_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                (a['now_iso'](), user['id'], user['display_name'], number, a['announcement_title'](payload.get('tab_index')),
                 payload.get('announce_mode', 'thai_only'), payload.get('thai_voice', a['VOICE_NAME']), payload.get('platform', ''), '', '[]', station_id()))
            hid = cursor.lastrowid
            details = dict(payload, station_id=station_id(), current=station()['name_th'])
            conn.execute('INSERT INTO announcement_events(history_id,event_type,event_at,details) VALUES(?,?,?,?)',
                         (hid, 'start', a['now_iso'](), json.dumps(details, ensure_ascii=False)))
        return hid

    def event(history_id, event_type, details=None):
        with db() as conn:
            row = conn.execute('SELECT user_id FROM announcement_history WHERE id=? AND station_id=?', (history_id, station_id())).fetchone()
        if not row or (current_user()['role'] != 'admin' and row['user_id'] != current_user()['id']):
            raise ValueError('ไม่พบประวัติของบัญชีนี้ในสถานีปัจจุบัน')
        return original_event(history_id, event_type, details)

    a['insert_history'] = insert_history
    a['add_history_event'] = event

    def history_page():
        filters = {k: request.args.get(k, '').strip() for k in ('date_from', 'date_to', 'train_num', 'username')}
        where, params = ['station_id=?'], [station_id()]
        for key, condition in (
            ('date_from', 'substr(started_at,1,10)>=?'), ('date_to', 'substr(started_at,1,10)<=?'),
            ('train_num', 'train_num LIKE ?'), ('username', 'username LIKE ?')):
            if filters[key]:
                where.append(condition)
                params.append('%' + filters[key] + '%' if key in {'train_num', 'username'} else filters[key])
        with db() as conn:
            rows = [dict(r) for r in conn.execute('SELECT * FROM announcement_history WHERE ' + ' AND '.join(where) + ' ORDER BY id DESC LIMIT 500', params).fetchall()]
        for r in rows:
            r['pause_count'] = len(json.loads(r.get('pause_times') or '[]'))
        return render_template_string(a['HISTORY_HTML'], management_css=a['MANAGEMENT_CSS'], histories=rows, filters=filters, current_user=current_user())

    def history_detail(history_id):
        with db() as conn:
            row = conn.execute('SELECT * FROM announcement_history WHERE id=? AND station_id=?', (history_id, station_id())).fetchone()
            if not row:
                abort(404)
            events = [dict(r) for r in conn.execute('SELECT * FROM announcement_events WHERE history_id=? ORDER BY id', (history_id,)).fetchall()]
        return render_template_string(a['HISTORY_DETAIL_HTML'], management_css=a['MANAGEMENT_CSS'], history=dict(row), events=events)

    app.view_functions['history_page'] = a['roles_required']('admin', 'auditor')(history_page)
    app.view_functions['history_detail'] = a['roles_required']('admin', 'auditor')(history_detail)

    def backup():
        payload = {'schema_version': 2, 'station': station(), 'created_at': a['now_iso'](), 'tables': {}}
        queries = {
            'schedule_versions': 'SELECT * FROM schedule_versions WHERE station_id=?',
            'trains': 'SELECT t.* FROM trains t JOIN schedule_versions v ON v.id=t.version_id WHERE v.station_id=?',
            'announcement_history': 'SELECT * FROM announcement_history WHERE station_id=?',
            'announcement_events': 'SELECT e.* FROM announcement_events e JOIN announcement_history h ON h.id=e.history_id WHERE h.station_id=?',
        }
        with db() as conn:
            for table, query in queries.items():
                payload['tables'][table] = [dict(r) for r in conn.execute(query, (station_id(),)).fetchall()]
        return send_file(io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')),
                         mimetype='application/json', as_attachment=True,
                         download_name=f"{station()['code']}_backup_{a['now_bangkok']().strftime('%Y%m%d_%H%M%S')}.json")

    def restore():
        upload = request.files.get('file')
        try:
            if not upload:
                raise ValueError('ไม่พบไฟล์สำรอง')
            payload = json.load(upload)
            schema = payload.get('schema_version', 1)
            if schema not in {1, 2}:
                raise ValueError('รุ่นไฟล์สำรองไม่รองรับ')
            if schema == 1 and station_id() != 1:
                raise ValueError('ไฟล์รุ่นเดิมใช้กู้คืนได้เฉพาะคลองบางพระ')
            if schema == 2 and payload.get('station', {}).get('code') != station()['code']:
                raise ValueError('ไฟล์สำรองเป็นของคนละสถานี')
            tables = payload.get('tables')
            required = ('schedule_versions', 'trains', 'announcement_history', 'announcement_events')
            if not isinstance(tables, dict) or any(not isinstance(tables.get(k), list) for k in required):
                raise ValueError('รูปแบบไฟล์สำรองไม่ครบถ้วน')
            versions, trains, histories, events = (tables[k] for k in required)
            # Validate relationships before deleting anything. Every write below is
            # inside one transaction and IDs are remapped to avoid other stations.
            vids = {v['id'] for v in versions}
            hids = {h['id'] for h in histories}
            if any(t['version_id'] not in vids for t in trains) or any(e['history_id'] not in hids for e in events):
                raise ValueError('ข้อมูลอ้างอิงในไฟล์สำรองไม่ครบ')
            if len(vids) != len(versions) or len(hids) != len(histories):
                raise ValueError('พบรหัสซ้ำในไฟล์สำรอง')
            with db() as conn:
                conn.execute('DELETE FROM announcement_history WHERE station_id=?', (station_id(),))
                conn.execute('DELETE FROM schedule_versions WHERE station_id=?', (station_id(),))
                vm, hm = {}, {}
                for v in versions:
                    cursor = conn.execute('''INSERT INTO schedule_versions(name,effective_date,status,created_at,created_by,station_id)
                        VALUES(?,?,?,?,?,?)''', (v['name'], v['effective_date'], v['status'], v['created_at'], current_user()['id'], station_id()))
                    vm[v['id']] = cursor.lastrowid
                for t in trains:
                    row = dict(t)
                    for key in ('arrival_hhmm', 'departure_hhmm', 'train_type', 'observed_platform'):
                        row.setdefault(key, '')
                    row.setdefault('dwell_minutes', None)
                    insert_train(conn, vm[t['version_id']], row)
                fields = ('started_at', 'username', 'train_num', 'announcement_type', 'announce_mode', 'voice', 'platform',
                          'message', 'generation_ms', 'playback_success', 'pause_times', 'stop_time', 'completed_at', 'failure_reason')
                for h in histories:
                    cursor = conn.execute(f"INSERT INTO announcement_history({','.join(fields)},station_id) VALUES({','.join('?' for _ in range(len(fields)+1))})",
                                          tuple(h.get(k) for k in fields) + (station_id(),))
                    hm[h['id']] = cursor.lastrowid
                for e in events:
                    conn.execute('INSERT INTO announcement_events(history_id,event_type,event_at,details) VALUES(?,?,?,?)',
                                 (hm[e['history_id']], e['event_type'], e['event_at'], e.get('details')))
            a['invalidate_train_cache']()
            flash('กู้คืนเฉพาะสถานีปัจจุบันแล้ว บัญชีผู้ใช้และสถานีอื่นคงเดิม')
        except (ValueError, KeyError, TypeError, *a['DB_INTEGRITY_ERRORS']) as exc:
            flash('กู้คืนไม่สำเร็จ: ' + str(exc))
        return redirect(scoped_url('admin_schedules'))

    app.view_functions['backup_data'] = a['roles_required']('admin')(backup)
    app.view_functions['restore_data'] = a['roles_required']('admin')(restore)

    def check_payload(data):
        idx = int(data.get('tab_index', -1))
        allowed_platforms = set(platform_options())
        data = dict(data, current=station()['name_th'])
        if idx in {1, 2, 4, 6, 10, 11}:
            suffixes = ['', '_2', '_3'] if idx in {1, 10} else ['']
            selected_platforms = []
            for suffix in suffixes:
                if suffix and not data.get('num' + suffix):
                    continue
                if str(data.get('platform' + suffix, '')) not in allowed_platforms:
                    raise ValueError('กรุณาเลือกชานชาลาจริงก่อนประกาศ')
                selected_platforms.append(str(data['platform' + suffix]))
                if idx == 10 and not str(data.get('next' + suffix) or '').strip():
                    raise ValueError('กรุณาระบุสถานีถัดไปของทุกขบวน')
            if idx == 10 and len(set(selected_platforms)) != len(selected_platforms):
                raise ValueError('รถเข้าพร้อมกันต้องระบุชานชาลาไม่ซ้ำกัน')
        if idx in {4, 12} and not str(data.get('next') or '').strip():
            raise ValueError('กรุณาตรวจและระบุสถานีถัดไปก่อนประกาศ')
        if idx in {3, 9}:
            allowed_pass_platforms = set(pass_platform_options())
            count = int(data.get('pass_count', 1)) if idx == 9 else 1
            if count < 1 or count > 3:
                raise ValueError('จำนวนขบวนที่ผ่านไม่ถูกต้อง')
            platforms = [str(data.get('pass_platform' + (f'_{i}' if i > 1 else ''), '')) for i in range(1, count + 1)]
            if any(p not in allowed_pass_platforms for p in platforms) or len(set(platforms)) != len(platforms):
                raise ValueError('กรุณาเลือกชานชาลาจริงของรถที่ผ่านโดยไม่ซ้ำกัน')
        for suffix in ('', '_2', '_3'):
            chosen = data.get(('arrival_time' if idx in {2, 5, 6, 10} else 'departure_time') + suffix)
            if chosen:
                data['time' + suffix] = chosen
        if idx not in {3, 7, 8, 9}:
            if not a['version_for_date']():
                raise ValueError('สถานีนี้ยังไม่มีตารางที่ประกาศใช้ กรุณาให้ผู้ดูแลตรวจฉบับร่างก่อน')
        return data

    def pass_items(data):
        try:
            count = int(data.get('pass_count', 1) or 1)
        except (TypeError, ValueError):
            count = 1
        count = max(1, min(3, count))
        allowed_types = set(a['EN_TRAIN_TYPES'])
        allowed_platforms = set(pass_platform_options())
        items = []
        for index in range(1, count + 1):
            suffix = '' if index == 1 else f'_{index}'
            train_type = str(data.get(f'train_type{suffix}', 'ทั่วไป') or 'ทั่วไป').strip()
            platform = str(data.get(f'pass_platform{suffix}', '') or '').strip()
            if train_type not in allowed_types:
                train_type = 'ทั่วไป'
            if platform not in allowed_platforms:
                raise ValueError(f'ชานชาลาของรถผ่านทางที่ {index} ไม่ถูกต้อง')
            items.append({'train_type': train_type, 'platform': platform})
        platforms = [item['platform'] for item in items]
        if len(set(platforms)) != len(platforms):
            raise ValueError('ชานชาลาของรถที่ผ่านพร้อมกันต้องไม่ซ้ำกัน')
        return items

    a['pass_train_items'] = pass_items

    original_is_chachoengsao = a['is_chachoengsao_terminal']
    def scoped_is_chachoengsao(name):
        return station_id() == 1 and original_is_chachoengsao(name)
    a['is_chachoengsao_terminal'] = scoped_is_chachoengsao

    for name in ('build_announcement', 'build_english_announcement'):
        original = a[name]
        def scoped_builder(data, original=original):
            return original(check_payload(data))
        a[name] = scoped_builder
    a['PRONUNCIATION_FIXES']['คลองอุดมชลจร'] = 'คลองอุดม ชนละจอน'
    a['EN_STATION_NAMES'].update({st['name_th']: st['name_en'] for st in seed['stations']})
    a['EN_STATION_NAMES'].update({
        'คลองอุดมชลจร': 'Khlong Udom Chonlachon',
        'หัวตะเข้': 'Hua Takhe',
        'ป้ายหยุดรถคลองอุดมชลจร': 'Khlong Udom Chonlachon Halt',
        'สถานีหัวตะเข้': 'Hua Takhe Station',
    })
    for st in seed['stations']:
        a['EN_STATION_NAMES']['สถานี' + st['name_th']] = st['name_en'] + ' Station'

    original_render = a['render_template_string']
    original_generate = a['generate_audio_segments']

    def register_audio(filenames):
        with db() as conn:
            for name in filenames:
                conn.execute('''INSERT INTO station_audio_access(station_id,filename) VALUES(?,?)
                    ON CONFLICT(station_id,filename) DO NOTHING''', (station_id(), name))

    def generate_audio(segments):
        try:
            filenames = original_generate(segments)
        except a['RemoteAudioPending'] as exc:
            register_audio(exc.filenames)
            raise
        register_audio(filenames)
        return filenames

    a['generate_audio_segments'] = generate_audio
    original_audio = app.view_functions['serve_audio']

    def audio(filename):
        if filename == a['CHIME_FILENAME']:
            return original_audio(filename)
        if not current_user():
            abort(401)
        with db() as conn:
            if not conn.execute('SELECT filename FROM station_audio_access WHERE station_id=? AND filename=?', (station_id(), filename)).fetchone():
                abort(404)
        response = original_audio(filename)
        response.headers['Cache-Control'] = 'private, max-age=86400'
        response.headers['Vary'] = 'Cookie'
        return response

    app.view_functions['serve_audio'] = audio
    original_status = app.view_functions['station_tts_check_status']

    def tts_status():
        items = (request.get_json(silent=True) or {}).get('job_ids')
        if not isinstance(items, list) or not 1 <= len(items) <= 3 or any(not isinstance(x, str) or not re.fullmatch('[a-f0-9]{32}', x) for x in items):
            return jsonify(status='error', message='Invalid job IDs'), 400
        with db() as conn:
            rows = conn.execute(f'''SELECT j.id FROM station_tts_jobs j
                JOIN station_audio_access x ON x.filename=j.filename
                WHERE x.station_id=? AND j.id IN ({','.join('?' for _ in items)})''', (station_id(), *items)).fetchall()
        if {r['id'] for r in rows} != set(items):
            abort(404)
        return original_status()

    app.view_functions['station_tts_check_status'] = a['roles_required']('admin', 'announcer')(tts_status)

    def audio_files():
        try:
            page = max(1, min(100000, int(request.args.get('page', 1))))
        except ValueError:
            page = 1
        q = request.args.get('q', '').strip()[:90]
        voice = request.args.get('voice', 'all')
        voices = {'all': None, 'th_male': 'th-TH-NiwatNeural', 'th_female': 'th-TH-PremwadeeNeural',
                  'en_male': 'en-US-GuyNeural', 'en_female': 'en-US-JennyNeural'}
        if voice not in voices:
            abort(400)
        where, params = ["j.state='complete'", 'j.mp3 IS NOT NULL', 'x.station_id=?'], [station_id()]
        if voices[voice]:
            where.append('j.voice=?'); params.append(voices[voice])
        if q:
            variants = [q, ' '.join(q)] if q.isascii() and q.isdigit() else [q]
            where.append('(' + ' OR '.join('LOWER(j.speech_text) LIKE LOWER(?)' for _ in variants) + ' OR LOWER(j.filename) LIKE LOWER(?))')
            params.extend('%' + v + '%' for v in variants + [q])
        clause = ' FROM station_tts_jobs j JOIN station_audio_access x ON x.filename=j.filename WHERE ' + ' AND '.join(where)
        with db() as conn:
            total = conn.execute('SELECT COUNT(*)' + clause, params).fetchone()[0]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            rows = conn.execute('SELECT j.filename,j.voice,j.speech_text,j.created_at,j.updated_at,LENGTH(j.mp3) AS file_size' + clause +
                                ' ORDER BY j.updated_at DESC,j.filename LIMIT 20 OFFSET ?', (*params, (page - 1) * 20)).fetchall()
        items = [dict(filename=r['filename'], voice=r['voice'], speech_text=r['speech_text'][:3000], preview=r['speech_text'][:155],
                      created_at=r['created_at'], updated_at=r['updated_at'], bytes=int(r['file_size'])) for r in rows]
        return jsonify(status='ok', items=items, total=total, page=page, pages=pages, page_size=20)

    def audio_status():
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) AS n,COALESCE(SUM(LENGTH(mp3)),0) AS b FROM station_tts_jobs WHERE state='complete' AND mp3 IS NOT NULL").fetchone()
            own = conn.execute('''SELECT COUNT(*) AS n,COALESCE(SUM(LENGTH(j.mp3)),0) AS b FROM station_tts_jobs j
                JOIN station_audio_access x ON x.filename=j.filename WHERE x.station_id=? AND j.state='complete' AND j.mp3 IS NOT NULL''', (station_id(),)).fetchone()
        return jsonify(status='ok', files=int(own['n']), stored_mb=round(int(total['b']) / 1048576, 2),
                       station_stored_mb=round(int(own['b']) / 1048576, 2), limit_mb=a['AUDIO_DB_CACHE_MAX_MB'],
                       storage='Supabase PostgreSQL' if postgres else 'SQLite',
                       note='จำนวนไฟล์เฉพาะสถานีนี้ · พื้นที่และเพดานเสียงรวมทุกสถานี · ลบแคชเก่าเมื่อเกินเพดาน')

    for endpoint, fn in {'audio_library_files': audio_files, 'audio_library_status': audio_status}.items():
        app.view_functions[endpoint] = a['roles_required']('admin')(fn)

    def render(template, **kwargs):
        if template == a['HTML_PAGE']:
            kwargs['station'] = station()
            if kwargs.get('schedule_version') is None:
                template = template.replace('<section class="voice-quick-panel"',
                    '<div style="padding:16px;background:#fff3cd;border-radius:12px;margin:12px 0">สถานีนี้ยังไม่มีตารางที่ประกาศใช้ ผู้ดูแลต้องตรวจวันเดินรถ เวลา และสถานีถัดไปในหน้าจัดการตารางรถก่อน</div><section class="voice-quick-panel"', 1)
        return original_render(template, **kwargs)

    a['render_template_string'] = render
    app.extensions['multi_station'] = {'schema_version': 2, 'stations': seed['stations'], 'migrate': migrate}


BANNER = '''
<div style="font-family:Sarabun,'Noto Sans Thai',sans-serif;background:#fff7e5;color:#4b2948;padding:12px 20px;border-bottom:2px solid #d7b45c;display:flex;gap:16px;align-items:center;flex-wrap:wrap">
<strong>🚉 สถานี{{ station.name_th }}</strong>
{% if current_user.role == 'admin' %}
<form id="station-switch-form" action="{{ url_for('index') }}" method="get" style="margin:0;display:flex;gap:8px;align-items:center">
<label for="station-switch">เลือกสถานี</label><select id="station-switch" name="station_id" style="padding:7px;border-radius:8px" onchange="this.form.submit()">
{% for s in station_options %}<option value="{{ s.id }}" {% if s.id==station.id %}selected{% endif %}>{{ s.name_th }}</option>{% endfor %}</select>
</form><span>ผู้ดูแลส่วนกลาง</span>
{% else %}<span>{{ current_user.display_name }}</span>{% endif %}
</div>'''

CONTEXT_SCRIPT = '''<script>
window.STATION_CONTEXT = __CONTEXT__;
(() => {
  const originalFetch = window.fetch.bind(window);
  window.fetch = function(input, init = {}) {
    const address = new URL(input instanceof Request ? input.url : input, location.href);
    if (address.origin === location.origin) {
      const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
      headers.set('X-Station-ID', String(window.STATION_CONTEXT.id));
      headers.set('X-CSRF-Token', window.STATION_CONTEXT.csrf);
      init = {...init, headers};
    }
    return originalFetch(input, init);
  };
})();
</script>'''


def patch_templates(a):
    template = a['ADMIN_SCHEDULE_HTML']
    template = template.replace('<option value="published">ประกาศใช้</option>', '', 1)
    old = '<div><label>เวลา HH:MM</label><input type="time" name="time_hhmm" value="{{ edit_train.time_hhmm if edit_train else \'\' }}" required></div>'
    new = '''<div><label>เวลาถึง</label><input type="time" name="arrival_hhmm" value="{{ edit_train.arrival_hhmm if edit_train else '' }}"></div>
<div><label>เวลาออก</label><input type="time" name="departure_hhmm" value="{{ edit_train.departure_hhmm if edit_train else '' }}"></div>
<div><label>เวลาเดิม (ใช้เมื่อไม่มีเวลาถึง–ออก)</label><input type="time" name="time_hhmm" value="{{ edit_train.time_hhmm if edit_train else '' }}"></div>
<div><label>ประเภทรถ</label><input name="train_type" value="{{ edit_train.train_type if edit_train else '' }}"></div>
<div class="full"><p class="muted">ระบุสถานีถัดไปและวันเดินรถที่ตรวจสอบแล้วก่อนประกาศใช้ ชานชาลาให้เจ้าหน้าที่เลือกตามการใช้งานจริง</p></div>'''
    assert old in template
    template = template.replace(old, new)
    template = template.replace('<button class="btn gold">บันทึกข้อมูลตาราง</button>',
        '<label><input type="checkbox" name="confirm_review" value="1" style="width:auto"> ตรวจวันเดินรถ เวลา และสถานีถัดไปของทุกขบวนแล้ว</label><button class="btn gold">บันทึกข้อมูลตาราง</button>')
    template = template.replace('<td>{{ t.time_hhmm }}</td>',
        '<td>{% if t.arrival_hhmm %}ถึง {{ t.arrival_hhmm }}<br>ออก {{ t.departure_hhmm }}<br><small>จอด {{ t.dwell_minutes }} นาที</small>{% else %}{{ t.time_hhmm }} (เวลาเดิม){% endif %}</td>')
    template = template.replace('direction, num, origin, dest, time, next, service_pattern, service_dates, enabled',
        'direction, num, origin, dest, arrival_hhmm, departure_hhmm, next_station, service_pattern, service_dates, enabled')
    template = template.replace('ตารางและประวัติปัจจุบันจะถูกแทนที่', 'ตารางและประวัติของสถานีนี้จะถูกแทนที่')
    a['ADMIN_SCHEDULE_HTML'] = template
    station_select = '''<label style="margin-top:10px">สถานีประจำบัญชี</label><select name="assigned_station_id" required>
{% for s in station_options %}<option value="{{ s.id }}" {% if s.id == station.id %}selected{% endif %}>{{ s.name_th }}</option>{% endfor %}</select>
<p class="muted">ผู้ประกาศและผู้ตรวจสอบเข้าได้เฉพาะสถานีประจำบัญชี ผู้ดูแลส่วนกลางเข้าได้ทุกสถานี</p>'''
    template = a['USERS_HTML'].replace('<label style="margin-top:10px">รหัสผ่านเริ่มต้น</label>',
        station_select + '<label style="margin-top:10px">รหัสผ่านเริ่มต้น</label>')
    template = template.replace('<div><input type="password" name="password" placeholder="รหัสใหม่ (เว้นว่างได้)" minlength="6"></div>',
        '''<div><label>สถานีประจำบัญชี</label><select name="assigned_station_id" required>{% for s in station_options %}<option value="{{ s.id }}" {% if s.id==u.station_id %}selected{% endif %}>{{ s.name_th }}</option>{% endfor %}</select></div>
<div><input type="password" name="password" placeholder="รหัสใหม่ (เว้นว่างได้)" minlength="6"></div>''')
    template = template.replace('<td>{{ role_labels[u.role] }}</td>',
        '<td>{{ role_labels[u.role] }}<br><small>{% for s in station_options %}{% if s.id==u.station_id %}{{ s.name_th }}{% endif %}{% endfor %}</small></td>')
    a['USERS_HTML'] = template

    # Keep the platform UI and its validation in the same full replacement file.
    # Every station keeps manual overrides after its initial platform is filled.
    html = a['HTML_PAGE']
    options = '''<option value="" selected>-- เลือกชานชาลาจริง --</option>
{% for platform in platform_options %}<option value="{{ platform }}">ชานชาลาที่ {{ platform }}</option>{% endfor %}'''
    html, select_count = re.subn(
        r'(<select\s+id="(?:platform|platform_2|platform_3)"[^>]*>).*?(</select>)',
        lambda match: match.group(1) + options + match.group(2), html, flags=re.S)
    if select_count != 3:
        raise ValueError('ไม่พบช่องเลือกชานชาลา 3 ช่องใน cloud_announce.py กรุณาใช้ไฟล์รุ่นที่จัดให้')

    def pass_buttons(match):
        target = match.group(2)
        buttons = '''{% for platform in pass_platform_options %}<button type="button" class="pass-platform-btn" data-platform="{{ platform }}" onclick="selectPassPlatform('__TARGET__','{{ platform }}')">ชานชาลา<strong>{{ platform }}</strong></button>{% endfor %}'''
        return match.group(1) + buttons.replace('__TARGET__', target) + match.group(3)

    html, pass_count = re.subn(
        r'(<div\s+class="pass-platform-grid"\s+data-platform-target="(pass_platform(?:_[23])?)">).*?(</div>)',
        pass_buttons, html, flags=re.S)
    if pass_count != 3:
        raise ValueError('ไม่พบปุ่มชานชาลารถผ่าน 3 ชุดใน cloud_announce.py กรุณาใช้ไฟล์รุ่นที่จัดให้')

    old_fill = 'if (platformEl) platformEl.value = "";'
    old_check = '!["1", "2", "3"].includes(String(platform))'
    if old_fill not in html or old_check not in html:
        raise ValueError('รูปแบบการเลือกชานชาลาใน cloud_announce.py ไม่ตรงกับรุ่นที่จัดให้')
    html = html.replace(old_fill, 'if (platformEl) platformEl.value = data.platform || "";', 1)
    html = html.replace(old_check,
        '!(window.STATION_CONTEXT.pass_platforms || ["1", "2", "3", "4", "5", "6"]).includes(String(platform))', 1)
    a['HTML_PAGE'] = html
