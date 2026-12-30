import subprocess, threading, re, os, sys, time, webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
CF_CANDIDATES = [
    r'C:\Program Files (x86)\cloudflared\cloudflared.exe',
    r'C:\Program Files\cloudflared\cloudflared.exe',
    'cloudflared',  # fallback: PATH
]
URL_FILE = os.path.join(ROOT, 'tunnel-url.txt')

# Load redis.env (Upstash credentials) into environment for the server
ENV_FILE = os.path.join(ROOT, 'redis.env')
server_env = dict(os.environ)
if os.path.exists(ENV_FILE):
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                server_env[k.strip()] = v.strip()

# 1. Start the web server
server = subprocess.Popen(
    [sys.executable, os.path.join(ROOT, 'server.py')],
    cwd=ROOT,
    env=server_env,
    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
)
print('Server started on port 8000')

# 2. Start cloudflared tunnel and capture the public URL
def run_tunnel():
    cf = next((c for c in CF_CANDIDATES if c == 'cloudflared' or os.path.exists(c)), CF_CANDIDATES[-1])
    try:
        proc = subprocess.Popen(
            [cf, 'tunnel', '--url', 'http://localhost:8000'],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
    except Exception as e:
        print('Tunnel failed to start:', e)
        return
    url = None
    try:
        for line in proc.stdout:
            line = line.strip()
            m = re.search(r'https://[a-zA-Z0-9-]+\.trycloudflare\.com', line)
            if m and not url:
                url = m.group(0)
                with open(URL_FILE, 'w') as f:
                    f.write(url)
                print('\n' + '=' * 60)
                print('  PUBLIC URL: ' + url)
                print('=' * 60 + '\n')
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
            # print cloudflared errors so user can see problems
            if 'ERR' in line or 'error' in line.lower():
                print('cloudflared:', line)
        proc.wait()
    except Exception:
        pass

threading.Thread(target=run_tunnel, daemon=True).start()

print('Local:  http://localhost:8000')
print('Keep this window open. Press Ctrl+C to stop everything.')
try:
    server.wait()
except KeyboardInterrupt:
    server.terminate()
