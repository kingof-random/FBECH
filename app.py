# -*- coding: utf-8 -*-
import json, os, re, sqlite3, datetime, secrets, werkzeug, requests
from urllib.parse import quote
from db_layer import connect as connect_database
from flask import Flask, request, jsonify, send_from_directory, render_template, abort, session
from werkzeug.security import generate_password_hash, check_password_hash
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('FBECH_DATA_DIR', os.path.join(BASE, 'instance'))
os.makedirs(DATA_DIR, exist_ok=True)
DB = os.path.join(DATA_DIR, 'fbech.db')
UPLOAD = os.path.join(DATA_DIR, 'uploads', 'evidence')
SRC = os.path.join(BASE, 'static', 'src')
os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(SRC, exist_ok=True)

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 40 * 1024 * 1024
app.config['JSON_AS_ASCII'] = False
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or 'local-development-only-change-me'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('COOKIE_SECURE', '1' if os.environ.get('RENDER') else '0') == '1'
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(hours=12)
limiter = Limiter(get_remote_address, app=app, default_limits=[])

STATUSES = ['Not Started', 'In Progress', 'Pending Verification', 'Verified', 'Failed', 'Not Applicable']
SEVERITIES = ['Critical', 'High', 'Medium', 'Low']
DOC_CATS = ['Design Assumptions', 'CAD Measurements', 'Material Selection', 'Procurement Records',
            'Welding & Fabrication', 'Engineering Calculations', 'Inspection Records',
            'Evidence & Photographs', 'Design Revision History']

def db():
    pg = connect_database()
    if pg is not None:
        return pg
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def storage_config():
    base = os.environ.get('SUPABASE_URL', '').rstrip('/')
    key = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
    bucket = os.environ.get('FBECH_BUCKET', 'fbech-evidence')
    if not base or not key:
        raise RuntimeError('Supabase Storage is not configured')
    return base, key, bucket

def storage_headers(key, content_type='application/octet-stream'):
    return {'apikey': key, 'Authorization': f'Bearer {key}', 'Content-Type': content_type}

def ensure_storage_bucket():
    base, key, bucket = storage_config()
    r = requests.post(f'{base}/storage/v1/bucket',
        headers=storage_headers(key, 'application/json'),
        json={'id': bucket, 'name': bucket, 'public': False, 'file_size_limit': 41943040},
        timeout=20)
    if r.status_code not in (200, 201, 400, 409):
        r.raise_for_status()

def storage_upload(path, file_obj, content_type):
    base, key, bucket = storage_config()
    ensure_storage_bucket()
    url = f'{base}/storage/v1/object/{quote(bucket, safe="")}/{quote(path, safe="/")}'
    r = requests.post(url, headers={**storage_headers(key, content_type or 'application/octet-stream'), 'x-upsert':'false'},
                      data=file_obj.read(), timeout=60)
    r.raise_for_status()

def storage_delete(path):
    base, key, bucket = storage_config()
    url = f'{base}/storage/v1/object/{quote(bucket, safe="")}'
    r = requests.delete(url, headers=storage_headers(key, 'application/json'), json={'prefixes':[path]}, timeout=30)
    if r.status_code not in (200, 204, 404):
        r.raise_for_status()

def storage_download(path):
    base, key, bucket = storage_config()
    url = f'{base}/storage/v1/object/{quote(bucket, safe="")}/{quote(path, safe="/")}'
    r = requests.get(url, headers={'apikey':key, 'Authorization':f'Bearer {key}'}, timeout=60)
    r.raise_for_status()
    return r.content

def init_auth():
    con = db()
    con.execute("""CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        email TEXT NOT NULL DEFAULT '',
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'member',
        created_at TEXT NOT NULL
    )""")
    # Prevent duplicate usernames that differ only by letter case.
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_idx ON users (lower(username))")
    # Additive migration for databases created by the earlier single-admin version.
    try:
        con.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass
    try:
        con.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
    except Exception:
        pass
    username = os.environ.get('FBECH_ADMIN_USERNAME', '').strip()
    password = os.environ.get('FBECH_ADMIN_PASSWORD', '')
    admin = con.execute('SELECT id FROM users WHERE lower(username)=lower(?)', (username,)).fetchone() if username else None
    if admin:
        con.execute("UPDATE users SET role='admin' WHERE id=?", (admin['id'],))
    elif username and password:
        con.execute('INSERT INTO users (username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)',
                    (username, '', generate_password_hash(password), 'admin', datetime.datetime.now().isoformat(timespec='seconds')))
    con.commit()
    con.close()

init_auth()
@app.before_request
def protect_private_data():
    path = request.path
    public_paths = ('/api/login', '/api/register', '/api/session', '/api/logout')
    public_rulebook = path.startswith('/api/rules/') or path == '/api/public-rules' or path.startswith('/source/page/') or path in ('/figures.json',)
    private_request = (path.startswith('/api/') and path not in public_paths and not public_rulebook) or path.startswith('/uploads/')
    if private_request:
        if not session.get('user_id'):
            return jsonify({'error': 'Authentication required'}), 401
        # Check the account on every private request so an admin removal revokes
        # an already-issued session instead of waiting for its cookie to expire.
        con = db()
        active_user = con.execute('SELECT username,role FROM users WHERE id=?', (session['user_id'],)).fetchone()
        con.close()
        if not active_user:
            session.clear()
            return jsonify({'error': 'Account is no longer active. Please contact the team admin.'}), 401
        session['username'] = active_user['username']
        session['role'] = active_user['role']
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and path.startswith('/api/') and path not in ('/api/login', '/api/register', '/api/logout'):
        if session.get('role') != 'admin':
            return jsonify({'error': 'Read-only team access. Only the admin can modify workspace records.'}), 403
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and path.startswith('/api/') and path not in ('/api/login', '/api/register'):
        expected = session.get('csrf_token')
        supplied = request.headers.get('X-CSRF-Token', '')
        if not expected or not secrets.compare_digest(expected, supplied):
            return jsonify({'error': 'Invalid or missing CSRF token'}), 403

@app.route('/api/session')
def auth_session():
    if not session.get('user_id'):
        return jsonify({'authenticated': False})
    con = db()
    user = con.execute('SELECT username,role FROM users WHERE id=?', (session['user_id'],)).fetchone()
    con.close()
    if not user:
        session.clear()
        return jsonify({'authenticated': False})
    session['username'] = user['username']
    session['role'] = user['role']
    return jsonify({'authenticated': True, 'username': user['username'], 'role': user['role'],
                    'csrf_token': session.get('csrf_token')})

@app.route('/api/login', methods=['POST'])
@limiter.limit('5 per minute')
def login():
    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    password = str(data.get('password', ''))
    con = db()
    user = con.execute('SELECT * FROM users WHERE lower(username)=lower(?)', (username,)).fetchone()
    con.close()
    if not user or not check_password_hash(user['password_hash'], password):
        return jsonify({'error': 'Incorrect username or password'}), 401
    session.clear()
    session['user_id'] = user['id']
    session['username'] = user['username']
    session['role'] = user['role']
    session['csrf_token'] = secrets.token_urlsafe(32)
    session.permanent = True
    return jsonify({'ok': True, 'username': user['username'], 'role': user['role'], 'csrf_token': session['csrf_token']})

@app.route('/api/register', methods=['POST'])
@limiter.limit('5 per minute')
def register():
    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', ''))
    if not re.fullmatch(r'[A-Za-z0-9_.-]{3,32}', username):
        return jsonify({'error': 'Username must be 3–32 characters using letters, numbers, dot, underscore or hyphen.'}), 400
    if len(email) > 254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        return jsonify({'error': 'Enter a valid email address.'}), 400
    if len(password) < 8 or len(password) > 128:
        return jsonify({'error': 'Password must be between 8 and 128 characters.'}), 400
    con = db()
    exists = con.execute('SELECT id FROM users WHERE lower(username)=lower(?)', (username,)).fetchone()
    if exists:
        con.close()
        return jsonify({'error': 'That username is already registered.'}), 409
    try:
        con.execute('INSERT INTO users (username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)',
                    (username, email, generate_password_hash(password), 'member', now()))
        con.commit()
    except Exception:
        con.close()
        return jsonify({'error': 'Could not create account. Try another username.'}), 409
    con.close()
    return jsonify({'ok': True, 'message': 'Account created. You can now sign in.'}), 201

@app.route('/api/admin/users')
def admin_users():
    if session.get('role') != 'admin':
        return jsonify({'error': 'Admin access required'}), 403
    con = db()
    users = [dict(r) for r in con.execute('SELECT id,username,email,role,created_at FROM users ORDER BY created_at,username')]
    con.close()
    return jsonify(users)

@app.route('/api/admin/users.csv')
def admin_users_csv():
    if session.get('role') != 'admin':
        return jsonify({'error': 'Admin access required'}), 403
    import csv, io
    from flask import Response
    con = db()
    users = con.execute('SELECT username,email FROM users ORDER BY username').fetchall()
    con.close()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['username', 'email'])
    for user in users:
        writer.writerow([user['username'], user['email'] or ''])
    return Response(output.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="team_members.csv"'})

@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
def admin_delete_user(user_id):
    if session.get('role') != 'admin':
        return jsonify({'error': 'Admin access required'}), 403
    if user_id == session.get('user_id'):
        return jsonify({'error': 'You cannot remove your own signed-in admin account.'}), 400
    con = db()
    target = con.execute('SELECT id,role FROM users WHERE id=?', (user_id,)).fetchone()
    if not target:
        con.close()
        return jsonify({'error': 'Account not found.'}), 404
    if target['role'] == 'admin':
        con.close()
        return jsonify({'error': 'Admin accounts cannot be removed from this screen.'}), 400
    con.execute('DELETE FROM users WHERE id=?', (user_id,))
    con.commit()
    con.close()
    return jsonify({'ok': True})

@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'ok': True})

def now():
    return datetime.datetime.now().isoformat(timespec='seconds')

def J(v):
    if v is None: return None
    try: return json.loads(v)
    except Exception: return v

def get_meta(con):
    return {r['key']: r['value'] for r in con.execute('SELECT key,value FROM meta')}

def check_row(r):
    d = dict(r)
    d['auto_result'] = evaluate(d, d.get('measured'))
    return d

def evaluate(c, measured):
    ev = c.get('eval') or 'none'
    if ev == 'none': return None
    if measured is None or str(measured).strip() == '': return None
    try:
        v = float(str(measured).strip())
    except Exception:
        return None
    if ev == 'min':
        return 'pass' if v >= c['min_val'] else 'fail'
    if ev == 'max':
        return 'pass' if v <= c['max_val'] else 'fail'
    if ev == 'range':
        return 'pass' if c['min_val'] <= v <= c['max_val'] else 'fail'
    return None

def load_rules(con, with_body=True):
    cols = 'id,part,article,number,title,kind,priority,page,status,article_title,part_title,components,xrefs,figures'
    if with_body:
        cols += ',body,plain,engineering,notes,table_data'
    out = []
    for r in con.execute(f'SELECT {cols} FROM rules ORDER BY page, id'):
        d = dict(r)
        for k in ('components','xrefs','figures','body','plain','engineering','notes','table_data'):
            if k in d: d[k] = J(d[k])
        out.append(d)
    return out

def load_checks(con):
    out = []
    for r in con.execute('SELECT * FROM checks ORDER BY sort_order, id'):
        out.append(check_row(r))
    return out

def stats(checks, issues, rules):
    total = len(checks)
    by = {s: 0 for s in STATUSES}
    for c in checks: by[c['status']] = by.get(c['status'], 0) + 1
    applicable = total - by.get('Not Applicable', 0)
    verified = by.get('Verified', 0)
    failed = by.get('Failed', 0)
    # article progress
    art = {}
    rule_art = {r['id']: r['article'] for r in rules}
    for c in checks:
        a = rule_art.get(c['rule_id'], '?')
        d = art.setdefault(a, {'article': a, 'total': 0, 'verified': 0, 'failed': 0, 'na': 0})
        d['total'] += 1
        if c['status'] == 'Verified': d['verified'] += 1
        if c['status'] == 'Failed': d['failed'] += 1
        if c['status'] == 'Not Applicable': d['na'] += 1
    for d in art.values():
        app = d['total'] - d['na']
        d['pct'] = round(100 * d['verified'] / app, 1) if app else 0.0
    # component progress
    comp = {}
    for c in checks:
        d = comp.setdefault(c['component'], {'component': c['component'], 'total': 0, 'verified': 0, 'failed': 0, 'na': 0})
        d['total'] += 1
        if c['status'] == 'Verified': d['verified'] += 1
        if c['status'] == 'Failed': d['failed'] += 1
        if c['status'] == 'Not Applicable': d['na'] += 1
    for d in comp.values():
        app = d['total'] - d['na']
        d['pct'] = round(100 * d['verified'] / app, 1) if app else 0.0
    # rules coverage
    rule_counts = {}
    for r in rules:
        a = r['article']
        d = rule_counts.setdefault(a, {'article': a, 'rules': 0, 'validated': 0, 'source_only': 0})
        d['rules'] += 1
        if r['status'] == 'validated': d['validated'] += 1
        else: d['source_only'] += 1
    return {
        'total_checks': total,
        'by_status': by,
        'applicable': applicable,
        'verified': verified,
        'failed': failed,
        'pending': by.get('Pending Verification', 0),
        'in_progress': by.get('In Progress', 0),
        'not_started': by.get('Not Started', 0),
        'not_applicable': by.get('Not Applicable', 0),
        'compliance_pct': round(100 * verified / applicable, 1) if applicable else 0.0,
        'worked_pct': round(100 * (applicable - by.get('Not Started', 0)) / applicable, 1) if applicable else 0.0,
        'evidence_pct': round(100 * sum(1 for c in checks if c.get('_evidence', 0) > 0) / total, 1) if total else 0.0,
        'article_progress': sorted(art.values(), key=lambda x: (x['article'].split('.')[0], int(x['article'].split('.')[1]))),
        'component_progress': sorted(comp.values(), key=lambda x: (-x['total'], x['component'])),
        'rule_coverage': sorted(rule_counts.values(), key=lambda x: (x['article'].split('.')[0], int(x['article'].split('.')[1]))),
        'open_issues': len([i for i in issues if i['status'] != 'Closed']),
        'critical_issues': len([i for i in issues if i['status'] != 'Closed' and i['severity'] in ('Critical', 'High')]),
        'total_rules': len(rules),
        'validated_rules': len([r for r in rules if r['status'] == 'validated']),
    }


@app.route('/healthz')
def healthz():
    return jsonify({'ok': True})

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/figures.json')
def figures_json():
    return send_from_directory('static', 'figures.json')

@app.route('/api/bootstrap')
def bootstrap():
    con = db()
    rules = load_rules(con, True)
    checks = load_checks(con)
    ev = [dict(r) for r in con.execute('SELECT * FROM evidence ORDER BY id')]
    evcount = {}
    for e in ev: evcount[e['check_id']] = evcount.get(e['check_id'], 0) + 1
    for c in checks: c['_evidence'] = evcount.get(c['id'], 0)
    docs = [dict(r) for r in con.execute('SELECT * FROM docs ORDER BY id DESC')]
    issues = [dict(r) for r in con.execute('SELECT * FROM issues ORDER BY id DESC')]
    revisions = [dict(r) for r in con.execute('SELECT * FROM revisions ORDER BY id DESC')]
    meta = get_meta(con)
    st = stats(checks, issues, rules)
    con.close()
    return jsonify({'meta': meta, 'rules': rules, 'checks': checks, 'evidence': ev,
                    'docs': docs, 'issues': issues, 'revisions': revisions, 'stats': st})

@app.route('/rulebook')
def public_rulebook():
    return render_template('public.html')

@app.route('/api/public-rules')
def public_rules():
    con = db()
    rows = con.execute('SELECT id,part,article,title,page,status FROM rules ORDER BY page,id').fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/rules/<rid>')
def rule(rid):
    con = db()
    r = con.execute('SELECT * FROM rules WHERE id=?', (rid,)).fetchone()
    con.close()
    if not r: abort(404)
    d = dict(r)
    for k in ('components','xrefs','figures','body','plain','engineering','notes','table_data'):
        d[k] = J(d[k])
    return jsonify(d)

@app.route('/api/checks/<cid>', methods=['POST'])
def update_check(cid):
    con = db()
    r = con.execute('SELECT * FROM checks WHERE id=?', (cid,)).fetchone()
    if not r:
        con.close(); abort(404)
    data = request.get_json(force=True, silent=True) or {}
    fields = {}
    if 'status' in data and data['status'] in STATUSES: fields['status'] = data['status']
    if 'measured' in data: fields['measured'] = data['measured'] if str(data['measured']).strip() != '' else None
    if 'remarks' in data: fields['remarks'] = data['remarks']
    if 'assignee' in data: fields['assignee'] = data['assignee']
    cur = dict(r)
    cur.update(fields)
    auto = evaluate(cur, cur.get('measured'))
    if 'status' not in fields and auto and cur.get('status') == 'Not Started':
        fields['status'] = 'Verified' if auto == 'pass' else 'Failed'
        cur['status'] = fields['status']
    if fields:
        sets = ', '.join(f'{k}=?' for k in fields)
        con.execute(f'UPDATE checks SET {sets}, updated_at=? WHERE id=?', list(fields.values()) + [now(), cid])
        con.commit()
    out = dict(con.execute('SELECT * FROM checks WHERE id=?', (cid,)).fetchone())
    out['auto_result'] = evaluate(out, out.get('measured'))
    evcount = con.execute('SELECT COUNT(*) FROM evidence WHERE check_id=?', (cid,)).fetchone()[0]
    con.close()
    return jsonify({'ok': True, 'check': out, 'evidence_count': evcount})

@app.route('/api/checks/<cid>/evidence', methods=['POST'])
def upload_evidence(cid):
    con = db()
    r = con.execute('SELECT id FROM checks WHERE id=?', (cid,)).fetchone()
    if not r:
        con.close(); abort(404)
    files = request.files.getlist('files')
    note = request.form.get('note', '')
    saved = []
    for f in files:
        if not f or f.filename == '': continue
        fn = werkzeug.utils.secure_filename(f.filename)
        ts = datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')
        stored = f'{ts}_{fn}'
        try:
            if os.environ.get('DATABASE_URL'):
                storage_upload(stored, f, f.mimetype)
            else:
                f.save(os.path.join(UPLOAD, stored))
        except Exception as exc:
            con.close()
            return jsonify({'error': f'Evidence storage failed: {str(exc)[:180]}'}), 503
        cur = con.execute('INSERT INTO evidence (check_id,filename,stored,note,uploaded_at) VALUES (?,?,?,?,?)',
                          (cid, fn, stored, note, now()))
        saved.append(dict(con.execute('SELECT * FROM evidence WHERE id=?', (cur.lastrowid,)).fetchone()))
    con.commit()
    evcount = con.execute('SELECT COUNT(*) FROM evidence WHERE check_id=?', (cid,)).fetchone()[0]
    con.close()
    return jsonify({'ok': True, 'saved': saved, 'evidence_count': evcount})

@app.route('/api/evidence/<int:eid>', methods=['DELETE'])
def delete_evidence(eid):
    con = db()
    r = con.execute('SELECT * FROM evidence WHERE id=?', (eid,)).fetchone()
    if not r:
        con.close(); abort(404)
    try:
        if os.environ.get('DATABASE_URL'):
            storage_delete(r['stored'])
        else:
            os.remove(os.path.join(UPLOAD, r['stored']))
    except Exception:
        pass
    con.execute('DELETE FROM evidence WHERE id=?', (eid,))
    con.commit()
    evcount = con.execute('SELECT COUNT(*) FROM evidence WHERE check_id=?', (r['check_id'],)).fetchone()[0]
    con.close()
    return jsonify({'ok': True, 'evidence_count': evcount})

@app.route('/api/docs', methods=['POST'])
def add_doc():
    con = db(); data = request.get_json(force=True)
    cur = con.execute('INSERT INTO docs (category,title,body,ref,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                      (data.get('category','Design Assumptions'), data.get('title',''), data.get('body',''), data.get('ref',''), now(), now()))
    con.commit()
    d = dict(con.execute('SELECT * FROM docs WHERE id=?', (cur.lastrowid,)).fetchone())
    con.close(); return jsonify({'ok': True, 'doc': d})

@app.route('/api/docs/<int:did>', methods=['PUT', 'DELETE'])
def edit_doc(did):
    con = db()
    if request.method == 'DELETE':
        con.execute('DELETE FROM docs WHERE id=?', (did,)); con.commit(); con.close()
        return jsonify({'ok': True})
    data = request.get_json(force=True)
    con.execute('UPDATE docs SET category=?,title=?,body=?,ref=?,updated_at=? WHERE id=?',
                (data.get('category'), data.get('title'), data.get('body'), data.get('ref'), now(), did))
    con.commit(); con.close(); return jsonify({'ok': True})

@app.route('/api/issues', methods=['POST'])
def add_issue():
    con = db(); data = request.get_json(force=True)
    cur = con.execute('INSERT INTO issues (title,detail,severity,status,rule_id,owner,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
                      (data.get('title',''), data.get('detail',''), data.get('severity','Medium'),
                       data.get('status','Open'), data.get('rule_id',''), data.get('owner',''), now(), now()))
    con.commit()
    d = dict(con.execute('SELECT * FROM issues WHERE id=?', (cur.lastrowid,)).fetchone())
    con.close(); return jsonify({'ok': True, 'issue': d})

@app.route('/api/issues/<int:iid>', methods=['PUT', 'DELETE'])
def edit_issue(iid):
    con = db()
    if request.method == 'DELETE':
        con.execute('DELETE FROM issues WHERE id=?', (iid,)); con.commit(); con.close()
        return jsonify({'ok': True})
    data = request.get_json(force=True)
    con.execute('UPDATE issues SET title=?,detail=?,severity=?,status=?,rule_id=?,owner=?,updated_at=? WHERE id=?',
                (data.get('title'), data.get('detail'), data.get('severity'), data.get('status'),
                 data.get('rule_id'), data.get('owner'), now(), iid))
    con.commit(); con.close(); return jsonify({'ok': True})

@app.route('/api/revisions', methods=['POST'])
def add_revision():
    con = db(); data = request.get_json(force=True)
    cur = con.execute('INSERT INTO revisions (rev,date,author,description) VALUES (?,?,?,?)',
                      (data.get('rev',''), data.get('date',''), data.get('author',''), data.get('description','')))
    con.commit()
    d = dict(con.execute('SELECT * FROM revisions WHERE id=?', (cur.lastrowid,)).fetchone())
    con.close(); return jsonify({'ok': True, 'revision': d})

@app.route('/api/revisions/<int:rid>', methods=['DELETE'])
def del_revision(rid):
    con = db(); con.execute('DELETE FROM revisions WHERE id=?', (rid,)); con.commit(); con.close()
    return jsonify({'ok': True})

@app.route('/api/meta', methods=['POST'])
def save_meta():
    if session.get('role') != 'admin':
        return jsonify({'error': 'Only the admin can change project settings.'}), 403
    con = db(); data = request.get_json(force=True)
    for k, v in data.items():
        con.execute('INSERT OR REPLACE INTO meta (key,value) VALUES (?,?)', (k, str(v)))
    con.commit(); con.close(); return jsonify({'ok': True})

@app.route('/api/dashboard')
def dashboard():
    con = db()
    rules = load_rules(con, False)
    checks = load_checks(con)
    ev = [dict(r) for r in con.execute('SELECT * FROM evidence')]
    evcount = {}
    for e in ev: evcount[e['check_id']] = evcount.get(e['check_id'], 0) + 1
    for c in checks: c['_evidence'] = evcount.get(c['id'], 0)
    issues = [dict(r) for r in con.execute('SELECT * FROM issues')]
    st = stats(checks, issues, rules)
    con.close()
    return jsonify(st)

@app.route('/source/page/<int:n>')
def source_page(n):
    if n < 1 or n > 100: abort(404)
    return send_from_directory(SRC, f'page-{n:03d}.jpg', max_age=86400)

@app.route('/uploads/<path:fn>')
def uploads(fn):
    if os.environ.get('DATABASE_URL'):
        try:
            from flask import Response
            data = storage_download(fn)
            return Response(data, mimetype='application/octet-stream',
                            headers={'Content-Disposition': f'attachment; filename="{os.path.basename(fn)}"'})
        except Exception:
            abort(404)
    return send_from_directory(UPLOAD, fn, as_attachment=True)

@app.route('/api/export')
def export():
    if session.get('role') != 'admin':
        return jsonify({'error': 'Only the admin can export a full workspace backup.'}), 403
    con = db()
    data = {
        'meta': get_meta(con),
        'rules': load_rules(con, True),
        'checks': load_checks(con),
        'evidence': [dict(r) for r in con.execute('SELECT * FROM evidence')],
        'docs': [dict(r) for r in con.execute('SELECT * FROM docs')],
        'issues': [dict(r) for r in con.execute('SELECT * FROM issues')],
        'revisions': [dict(r) for r in con.execute('SELECT * FROM revisions')],
    }
    con.close()
    return jsonify(data)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=False, threaded=True)
