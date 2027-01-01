import http.server
import socketserver
import os
import urllib.parse
import urllib.request
import hmac
import hashlib
import json
import secrets
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('PORT', 8000))
USERS_PATH = os.path.join(ROOT, 'users.json')
CONFIG_PATH = os.path.join(ROOT, 'config.json')

SECRET_PATH = os.path.join(ROOT, '.secret')
SECRET = os.environ.get('SESSION_SECRET')
if not SECRET:
    if os.path.exists(SECRET_PATH):
        try:
            with open(SECRET_PATH, 'r') as f:
                SECRET = f.read().strip()
        except Exception:
            SECRET = None
    if not SECRET:
        # Stable fallback — survives restarts/redeploys so users don't get logged out.
        # Override with SESSION_SECRET env var for production.
        SECRET = 'pfm-' + hashlib.sha256(b'poultry-farm-manager-session-key').hexdigest()[:48]
        try:
            with open(SECRET_PATH, 'w') as f:
                f.write(SECRET)
        except Exception:
            pass


# ---- Optional persistent storage: Upstash Redis (survives Render redeploys) ----
REDIS_URL = os.environ.get('UPSTASH_REDIS_REST_URL')
REDIS_TOKEN = os.environ.get('UPSTASH_REDIS_REST_TOKEN')
REDIS_KEY = 'pf_users_v1'


def redis_cmd(*args):
    if not REDIS_URL or not REDIS_TOKEN:
        return None
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(list(args)).encode(),
        headers={'Authorization': 'Bearer ' + REDIS_TOKEN, 'Content-Type': 'application/json'}
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r).get('result')


def redis_available():
    if not REDIS_URL or not REDIS_TOKEN:
        return False
    try:
        return redis_cmd('PING') == 'PONG'
    except Exception:
        return False


USE_REDIS = redis_available()


def load_users():
    users = {}
    if USE_REDIS:
        try:
            raw = redis_cmd('GET', REDIS_KEY)
            if raw:
                users = json.loads(raw)
        except Exception:
            users = {}
    if not USE_REDIS or not users:
        # File fallback — also used when Redis is empty/unreachable
        if os.path.exists(USERS_PATH):
            try:
                with open(USERS_PATH, 'r') as f:
                    file_users = json.load(f)
                if isinstance(file_users, dict) and file_users:
                    users = file_users
            except Exception:
                # Corrupt file — preserve it for recovery, start fresh
                try:
                    os.replace(USERS_PATH, USERS_PATH + '.corrupt')
                except Exception:
                    pass
    if not isinstance(users, dict):
        users = {}
    if users:
        # Ensure default admin always exists AND stays first (owner = first key)
        if 'admin' not in users:
            salt = secrets.token_hex(16)
            admin_entry = {
                'salt': salt,
                'hash': hashlib.pbkdf2_hmac('sha256', b'admin123', salt.encode(), 100000).hex(),
                'farm': 'Thakaryan Poultry Farm'
            }
            users = {'admin': admin_entry, **users}
        elif next(iter(users)) != 'admin':
            # admin exists but not first — move it to front so owner check works
            users = {'admin': users['admin'], **{k: v for k, v in users.items() if k != 'admin'}}
        return users
    # First run: migrate admin from config.json if present
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, 'r') as f:
            cfg = json.load(f)
        u = cfg.get('admin_user', 'admin')
        p = cfg.get('admin_password', 'admin123')
        salt = secrets.token_hex(16)
        users[u] = {
            'salt': salt,
            'hash': hashlib.pbkdf2_hmac('sha256', p.encode(), salt.encode(), 100000).hex(),
            'farm': 'Thakaryan Poultry Farm'
        }
    if not users:
        # Fresh install (e.g. Render deploy): create default admin
        salt = secrets.token_hex(16)
        users['admin'] = {
            'salt': salt,
            'hash': hashlib.pbkdf2_hmac('sha256', b'admin123', salt.encode(), 100000).hex(),
            'farm': 'Thakaryan Poultry Farm'
        }
    return users


def save_users(users):
    if USE_REDIS:
        try:
            redis_cmd('SET', REDIS_KEY, json.dumps(users))
            return
        except Exception:
            pass  # Redis down — fall back to file so data is never lost
    tmp = USERS_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(users, f, indent=2)
    os.replace(tmp, USERS_PATH)


def hash_pw(pwd, salt):
    return hashlib.pbkdf2_hmac('sha256', pwd.encode(), salt.encode(), 100000).hex()


def session_token(user):
    return hmac.new(SECRET.encode(), ('sess:' + user).encode(), hashlib.sha256).hexdigest()


BLOCKED_FILES = {'server.py', 'config.json', 'users.json', 'users.json.tmp', 'users.json.corrupt', '.secret',
                 'start_all.py', 'start.bat', 'render.yaml', 'requirements.txt', '.gitignore'}
BLOCKED_DIRS = {'.git', 'bore', '__pycache__'}
USERS_LOCK = threading.Lock()


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def users(self):
        return load_users()

    def session_user(self):
        cookie = self.headers.get('Cookie', '')
        sess = None
        user = None
        for part in cookie.split(';'):
            if '=' in part:
                k, v = part.strip().split('=', 1)
                if k == 'session':
                    sess = v
                elif k == 'user':
                    user = urllib.parse.unquote(v)
        if not sess or not user or '.' not in sess:
            return None
        u, tok = sess.split('.', 1)
        if u != user:
            return None
        if hmac.compare_digest(tok, session_token(u)):
            return u
        return None

    def redirect(self, location, cookies=None):
        self.send_response(302)
        self.send_header('Location', location)
        for c in cookies or []:
            self.send_header('Set-Cookie', c)
        self.end_headers()

    def serve_file(self, path, status=200, content_type=None, content=None):
        if content is None:
            with open(os.path.join(ROOT, path), 'rb') as f:
                content = f.read()
        if content_type is None:
            content_type = 'text/html; charset=utf-8'
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(content)))
        if path.endswith('.html'):
            self.send_header('Cache-Control', 'no-cache')  # always revalidate pages
        self.end_headers()
        self.wfile.write(content)

    def serve_login(self, error=None, info=None):
        with open(os.path.join(ROOT, 'login.html'), 'rb') as f:
            content = f.read()
        msg = ''
        if error:
            msg = f'<div class="error">{error}</div>'
        elif info:
            msg = f'<div class="info">{info}</div>'
        content = content.replace(b'<!--ERROR-->', msg.encode())
        self.serve_file('login.html', content=content)

    def serve_register(self, error=None, info=None):
        with open(os.path.join(ROOT, 'register.html'), 'rb') as f:
            content = f.read()
        msg = ''
        if error:
            msg = f'<div class="error">{error}</div>'
        elif info:
            msg = f'<div class="info">{info}</div>'
        content = content.replace(b'<!--ERROR-->', msg.encode())
        self.serve_file('register.html', content=content)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        users = self.users()

        if path == '/login':
            if self.session_user():
                self.redirect('/')
            else:
                self.serve_login()
            return

        if path == '/register':
            if self.session_user():
                self.redirect('/')
            else:
                self.serve_register()
            return

        if path == '/api/users':
            users = self.users()
            sess = self.session_user()
            if not sess or sess != next(iter(users), None):
                self.send_error(403, 'Forbidden')
                return
            data = [{'username': u, 'farm': v.get('farm', ''), 'mobile': v.get('mobile', ''), 'email': v.get('email', ''),
                     'accepted': bool(v.get('accepted', u == next(iter(users), None)))}
                    for u, v in users.items()]
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == '/api/data':
            sess = self.session_user()
            users = self.users()
            if not sess or sess not in users:
                self.send_error(403, 'Forbidden')
                return
            owner = next(iter(users), None)
            out = {'me': sess, 'isOwner': sess == owner, 'owner': owner, 'users': {}}
            for u, v in users.items():
                accepted = bool(v.get('accepted', u == owner))
                # Non-owner sees: self + owner + accepted users only
                if sess != owner and u != sess and u != owner and not accepted:
                    continue
                out['users'][u] = {'accepted': accepted, 'data': v.get('data')}
            body = json.dumps(out).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == '/logout':
            self.redirect('/login', [
                'session=; Max-Age=0; Path=/',
                'user=; Max-Age=0; Path=/',
                'owner=; Max-Age=0; Path=/',
            ])
            return

        if not self.session_user():
            self.redirect('/register' if not users else '/login')
            return

        parts = [p for p in path.split('/') if p]
        if any(p in BLOCKED_DIRS for p in parts) or (parts and parts[-1] in BLOCKED_FILES):
            self.send_error(403, 'Forbidden')
            return

        super().do_GET()

    FARM_COLLECTIONS = ('sales', 'expenses', 'birds', 'feed', 'health')

    def apply_farm_writes(self, users, sess, farm_writes):
        """Merge member-submitted records into farms owned by other users.
        Records keep their 'by' tag; only the writer's own records can be
        updated/deleted — existing records of others are never clobbered."""
        for fid, fw in farm_writes.items():
            if not isinstance(fid, str) or not isinstance(fw, dict):
                continue
            incoming = fw.get('data') or {}
            tomb = fw.get('tomb') or {}
            # locate the farm's owner
            owner = None
            for u, v in users.items():
                ud = v.get('data') or {}
                if any(f.get('id') == fid for f in (ud.get('farms') or [])):
                    owner = u
                    break
            if not owner or owner == sess:
                continue  # own farms handled by the normal data path
            od = users[owner].setdefault('data', {})
            od.setdefault('data', {})
            fd = od['data'].get(fid)
            if fd is None:
                fd = {k: [] for k in self.FARM_COLLECTIONS}
                od['data'][fid] = fd
            # apply tombstones — only records written by this user
            for coll, ids in tomb.items():
                if coll not in self.FARM_COLLECTIONS or not isinstance(ids, list):
                    continue
                idset = set(ids)
                fd[coll] = [r for r in (fd.get(coll) or [])
                            if not (r.get('id') in idset and r.get('by') == sess)]
            # merge collections by record id
            for coll in self.FARM_COLLECTIONS:
                inc = incoming.get(coll)
                if not isinstance(inc, list):
                    continue
                byid = {r.get('id'): r for r in (fd.get(coll) or []) if isinstance(r, dict)}
                for r in inc:
                    if not isinstance(r, dict):
                        continue
                    rid = r.get('id')
                    if rid not in byid or r.get('by') == sess:
                        byid[rid] = r  # new record, or writer updating own record
                fd[coll] = list(byid.values())

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            length = 0
        if length > 5 * 1024 * 1024:
            self.send_error(413, 'Payload too large')
            return
        body = self.rfile.read(length).decode('utf-8', 'replace')
        params = urllib.parse.parse_qs(body)

        if path == '/login':
            user = params.get('username', [''])[0].strip()
            pwd = params.get('password', [''])[0]
            users = self.users()
            if user not in users:
                # Allow login with registered email ID
                match = next((k for k, v in users.items() if v.get('email', '').lower() == user.lower()), None)
                if match:
                    user = match
            if user not in users:
                self.serve_login(error='Incorrect — pehle register karein.')
                return
            u = users[user]
            if hmac.compare_digest(hash_pw(pwd, u['salt']), u['hash']):
                sess = f"{user}.{session_token(user)}"
                owner = '1' if user == next(iter(users)) else '0'
                maxage = 30 * 24 * 3600  # 30 days
                cookies = [
                    f'session={sess}; Path=/; HttpOnly; SameSite=Lax; Max-Age={maxage}',
                    f'user={urllib.parse.quote(user)}; Path=/; SameSite=Lax; Max-Age={maxage}',
                    f'owner={owner}; Path=/; SameSite=Lax; Max-Age={maxage}',
                ]
                self.redirect('/', cookies)
            else:
                self.serve_login(error='Incorrect password.')
            return

        if path == '/register':
            with USERS_LOCK:
                farm = params.get('farm', [''])[0].strip()
                mobile = params.get('mobile', [''])[0].strip()
                email = params.get('email', [''])[0].strip()
                user = params.get('username', [''])[0].strip()
                pwd = params.get('password', [''])[0]
                pwd2 = params.get('password2', [''])[0]
                users = self.users()
                if user in users:
                    self.serve_register(error='Incorrect — username already taken hai.')
                    return
                if not user.replace('_', '').isalnum() or not (3 <= len(user) <= 30):
                    self.serve_register(error='Incorrect username — sirf letters, numbers, underscore (3-30 chars).')
                    return
                if not farm or not user or not pwd or not mobile or not email:
                    self.serve_register(error='Incorrect — saare fields bharna zaroori hai.')
                    return
                if len(mobile) != 10 or not mobile.isdigit():
                    self.serve_register(error='Incorrect mobile number — 10 digit hona chahiye.')
                    return
                if '@' not in email or '.' not in email.split('@')[-1]:
                    self.serve_register(error='Incorrect email address.')
                    return
                email_l = email.lower()
                if any(v.get('email', '').lower() == email_l for v in users.values()):
                    self.serve_register(error='Incorrect — ye email ID pehle se registered hai.')
                    return
                if pwd != pwd2:
                    self.serve_register(error='Incorrect — passwords match nahi karte.')
                    return
                if len(pwd) < 4:
                    self.serve_register(error='Incorrect — password kam se kam 4 characters ka ho.')
                    return
                salt = secrets.token_hex(16)
                users[user] = {
                    'salt': salt,
                    'hash': hash_pw(pwd, salt),
                    'farm': farm,
                    'mobile': mobile,
                    'email': email
                }
                save_users(users)
                # Auto-login after register
                sess = f"{user}.{session_token(user)}"
                owner = '1' if user == next(iter(users)) else '0'
                maxage = 30 * 24 * 3600  # 30 days
                cookies = [
                    f'session={sess}; Path=/; HttpOnly; SameSite=Lax; Max-Age={maxage}',
                    f'user={urllib.parse.quote(user)}; Path=/; SameSite=Lax; Max-Age={maxage}',
                    f'owner={owner}; Path=/; SameSite=Lax; Max-Age={maxage}',
                ]
                self.redirect('/', cookies)
            return

        if path == '/api/data':
            with USERS_LOCK:
                sess = self.session_user()
                users = self.users()
                if not sess or sess not in users:
                    self.send_error(403, 'Forbidden')
                    return
                try:
                    payload = json.loads(body or '{}')
                except Exception:
                    self.send_error(400)
                    return
                data = payload.get('data')
                if not isinstance(data, dict):
                    self.send_error(400, 'Invalid data')
                    return
                users[sess]['data'] = data
                # Members may also write records into farms owned by others (shared entry).
                # farmWrites: {farmId: {data: {sales:[],...}, tomb: {sales:[ids]}}}
                farm_writes = payload.get('farmWrites')
                if isinstance(farm_writes, dict):
                    self.apply_farm_writes(users, sess, farm_writes)
                save_users(users)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{}')
            return

        if path == '/api/accept':
            with USERS_LOCK:
                sess = self.session_user()
                users = self.users()
                if not sess or sess != next(iter(users), None):
                    self.send_error(403, 'Forbidden')
                    return
                try:
                    payload = json.loads(body or '{}')
                except Exception:
                    self.send_error(400)
                    return
                target = payload.get('username', '')
                if not isinstance(target, str):
                    self.send_error(400, 'Invalid username')
                    return
                if target in users:
                    users[target]['accepted'] = True
                    save_users(users)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{}')
                return

        self.send_error(404)

    def end_headers(self):
        # Pages must always revalidate — prevents stale cached HTML on phones
        p = urllib.parse.urlparse(self.path).path
        if p == '/' or p.endswith('.html'):
            self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def guess_type(self, path):
        ext = os.path.splitext(path)[1].lower()
        return {
            '.html': 'text/html; charset=utf-8',
            '.css': 'text/css; charset=utf-8',
            '.js': 'application/javascript; charset=utf-8',
            '.json': 'application/json',
            '.svg': 'image/svg+xml',
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.ico': 'image/x-icon',
            '.webmanifest': 'application/manifest+json',
        }.get(ext, 'application/octet-stream')

    def log_message(self, format, *args):
        pass


if __name__ == '__main__':
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    socketserver.ThreadingTCPServer.daemon_threads = True
    with socketserver.ThreadingTCPServer(('0.0.0.0', PORT), Handler) as httpd:
        print(f'Server running at http://localhost:{PORT} (storage={"redis" if USE_REDIS else "file"})')
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print('\nServer stopped.')
