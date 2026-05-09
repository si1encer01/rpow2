#!/usr/bin/env python3
import argparse, http.cookiejar, json, os, pathlib, random, signal, subprocess, threading, time, urllib.error, urllib.request

API = 'https://api.rpow2.com'
BASE = pathlib.Path(os.environ.get('RPOW2_HOME', pathlib.Path(__file__).resolve().parent))
COOKIE_PATH = BASE / 'cookies.txt'
MINER = str(BASE / 'rpow2_miner')
# Current rpow2.com/#/mine frontend (2026-05-09):
#   API base: https://api.rpow2.com
#   fetch(..., { credentials: 'include' })
#   /challenge: POST with no JSON body/content-type
#   /mint: POST JSON {challenge_id, solution_nonce}
# Keep our native client close to browser request shape so server/CDN policy
# changes are less likely to classify it as a non-browser client.
BROWSER_UA = os.environ.get(
    'RPOW2_USER_AGENT',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
)
BROWSER_HEADERS = {
    'user-agent': BROWSER_UA,
    'accept': 'application/json, text/plain, */*',
    'accept-language': 'en-US,en;q=0.9',
    'origin': 'https://rpow2.com',
    'referer': 'https://rpow2.com/',
    'sec-fetch-site': 'same-site',
    'sec-fetch-mode': 'cors',
    'sec-fetch-dest': 'empty',
}
stop = threading.Event()
children = {}
children_lock = threading.Lock()
stats_lock = threading.Lock()
stats = {
    'minted': 0,
    'errors': 0,
    'hashes': 0,
    'active_miners': 0,
    'challenge_http_ms': 0.0,
    'mint_http_ms': 0.0,
}

def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)

def load_cookie_header():
    cj = http.cookiejar.MozillaCookieJar(str(COOKIE_PATH))
    cj.load(ignore_discard=True, ignore_expires=True)
    return '; '.join([f'{c.name}={c.value}' for c in cj])

def api(method, path, cookie, payload=None, timeout=30):
    data = None
    headers = dict(BROWSER_HEADERS)
    headers['cookie'] = cookie
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['content-type'] = 'application/json'
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', 'replace')
            if resp.status == 204 or not body:
                return None
            return json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace')
        try:
            detail = json.loads(body)
        except Exception:
            detail = {'status': e.code, 'body': body[:500]}
        raise RuntimeError(f'HTTP {e.code} {path}: {detail}')

def api_retry(method, path, cookie, payload=None, timeout=30, attempts=4, base_sleep=0.4):
    last = None
    for i in range(attempts):
        try:
            return api(method, path, cookie, payload=payload, timeout=timeout)
        except Exception as e:
            last = e
            msg = str(e)
            transient = (
                'HTTP 429' in msg or
                'HTTP 500' in msg or
                'HTTP 502' in msg or
                'HTTP 503' in msg or
                'HTTP 504' in msg or
                'HTTP 520' in msg or
                'HTTP 522' in msg or
                'RATE_LIMITED' in msg or
                'Bad Gateway' in msg or
                'Service Temporarily Unavailable' in msg or
                'Gateway Time-out' in msg or
                'Connection reset by peer' in msg or
                'Connection refused' in msg or
                'UNEXPECTED_EOF' in msg or
                'Remote end closed connection' in msg or
                'handshake operation timed out' in msg or
                'Temporary failure in name resolution' in msg or
                'urlopen error' in msg or
                'timed out' in msg
            )
            if not transient or i == attempts - 1:
                raise
            time.sleep(base_sleep * (2 ** i) * random.uniform(0.75, 1.35))
    raise last

def parse_found(out):
    for line in out.splitlines():
        if line.startswith('FOUND '):
            parts = line.split()
            return parts[1], int(parts[2]), float(parts[3]), float(parts[4])
    raise RuntimeError(f'no FOUND line: {out[-500:]}')

def worker(wid, threads_per_worker, cookie, local_difficulty_bits=0, miner_timeout=900,
           challenge_attempts=4, challenge_base_sleep=0.7,
           mint_attempts=10, mint_base_sleep=0.8,
           error_sleep_min=1.0, error_sleep_max=3.5,
           error_log_every=1):
    def sleep_error():
        lo = max(0.0, float(error_sleep_min))
        hi = max(lo, float(error_sleep_max))
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def should_log_error(err_n):
        every = int(error_log_every or 1)
        return every <= 1 or err_n <= 20 or (err_n % every == 0)

    while not stop.is_set():
        child = None
        try:
            t0 = time.time()
            ch = api_retry('POST', '/challenge', cookie, timeout=30, attempts=challenge_attempts, base_sleep=challenge_base_sleep)
            t1 = time.time()
            cid = ch['challenge_id']
            prefix = ch['nonce_prefix']
            diff = int(ch['difficulty_bits'])
            solve_diff = max(diff, int(local_difficulty_bits or 0))
            with stats_lock:
                stats['challenge_http_ms'] += (t1 - t0) * 1000
                stats['active_miners'] += 1
            child = subprocess.Popen([MINER, prefix, str(solve_diff), str(threads_per_worker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            with children_lock:
                children[wid] = child
            out, err = child.communicate(timeout=miner_timeout)
            rc = child.returncode
            with children_lock:
                children.pop(wid, None)
            child = None
            with stats_lock:
                stats['active_miners'] -= 1
            if rc != 0:
                raise RuntimeError(f'miner rc={rc}; stderr={err[-300:]} stdout={out[-300:]}')
            if stop.is_set():
                break
            if err and 'PROGRESS' in err:
                # keep stderr bounded; aggregate reports are enough
                pass
            nonce, hashes, elapsed, rate = parse_found(out)
            t2 = time.time()
            minted = api_retry('POST', '/mint', cookie, {'challenge_id': cid, 'solution_nonce': nonce}, timeout=45, attempts=mint_attempts, base_sleep=mint_base_sleep)
            t3 = time.time()
            with stats_lock:
                stats['minted'] += 1
                stats['hashes'] += hashes
                stats['mint_http_ms'] += (t3 - t2) * 1000
                minted_n = stats['minted']
            if minted_n <= 10 or minted_n % 50 == 0:
                token = minted.get('token', {}) if isinstance(minted, dict) else {}
                log(f'worker={wid} mint#{minted_n} token={token.get("id", "?")} diff={diff} solve_diff={solve_diff} hashes={hashes} mine_s={elapsed:.3f} miner_rate={rate:.1f}MH/s')
        except subprocess.TimeoutExpired:
            with stats_lock:
                stats['errors'] += 1
                err_n = stats['errors']
                if stats['active_miners'] > 0:
                    stats['active_miners'] -= 1
            with children_lock:
                p = children.pop(wid, None)
            if p:
                p.kill()
            if should_log_error(err_n):
                log(f'worker={wid} ERROR#{err_n} miner timeout')
            sleep_error()
        except Exception as e:
            with stats_lock:
                stats['errors'] += 1
                err_n = stats['errors']
                if child is not None and stats['active_miners'] > 0:
                    stats['active_miners'] -= 1
            with children_lock:
                children.pop(wid, None)
            if should_log_error(err_n):
                log(f'worker={wid} ERROR#{err_n} {e}')
            sleep_error()

def reporter(workers, threads_per_worker, interval, local_difficulty_bits=0):
    last_t = time.time()
    last_m = 0
    last_h = 0
    while not stop.wait(interval):
        now = time.time()
        with stats_lock:
            s = dict(stats)
        dm = s['minted'] - last_m
        dh = s['hashes'] - last_h
        dt = now - last_t
        log(f'REPORT workers={workers} threads_per_worker={threads_per_worker} target_threads={workers*threads_per_worker} local_difficulty_bits={local_difficulty_bits} active_miners={s["active_miners"]} minted={s["minted"]} +{dm}/{dt:.1f}s mint_rate={dm/dt:.2f}/s errors={s["errors"]} hash_rate_effective={dh/dt/1e6:.1f}MH/s')
        last_t, last_m, last_h = now, s['minted'], s['hashes']

def handle_signal(signum, frame):
    log(f'received signal {signum}, stopping')
    stop.set()
    with children_lock:
        ps = list(children.values())
    for p in ps:
        try:
            p.send_signal(signal.SIGINT)
        except Exception:
            pass

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--workers', type=int, default=64)
    ap.add_argument('--threads-per-worker', type=int, default=6)
    ap.add_argument('--report-interval', type=int, default=10)
    ap.add_argument('--local-difficulty-bits', type=int, default=int(os.environ.get('RPOW2_LOCAL_DIFFICULTY_BITS', '0')), help='solve at least this many trailing zero bits locally; higher than server difficulty keeps CPU busy and still submits valid solutions')
    ap.add_argument('--miner-timeout', type=int, default=int(os.environ.get('RPOW2_MINER_TIMEOUT', '900')))
    ap.add_argument('--start-stagger', type=float, default=float(os.environ.get('RPOW2_START_STAGGER', '0.2')))
    ap.add_argument('--challenge-attempts', type=int, default=int(os.environ.get('RPOW2_CHALLENGE_ATTEMPTS', '4')))
    ap.add_argument('--challenge-base-sleep', type=float, default=float(os.environ.get('RPOW2_CHALLENGE_BASE_SLEEP', '0.7')))
    ap.add_argument('--mint-attempts', type=int, default=int(os.environ.get('RPOW2_MINT_ATTEMPTS', '10')))
    ap.add_argument('--mint-base-sleep', type=float, default=float(os.environ.get('RPOW2_MINT_BASE_SLEEP', '0.8')))
    ap.add_argument('--error-sleep-min', type=float, default=float(os.environ.get('RPOW2_ERROR_SLEEP_MIN', '1.0')))
    ap.add_argument('--error-sleep-max', type=float, default=float(os.environ.get('RPOW2_ERROR_SLEEP_MAX', '3.5')))
    ap.add_argument('--error-log-every', type=int, default=int(os.environ.get('RPOW2_ERROR_LOG_EVERY', '1')), help='log first 20 errors, then every N errors; 1 logs all')
    args = ap.parse_args()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    cookie = load_cookie_header()
    try:
        me = api_retry('GET', '/me', cookie, attempts=5, timeout=20, base_sleep=1.0)
    except Exception as e:
        log(f'WARN /me unavailable at startup: {e}; starting workers anyway')
        me = {}
    log(f'starting rpow2 pool email={me.get("email", "?")} balance={me.get("balance_base_units", me.get("balance", "?"))} workers={args.workers} threads_per_worker={args.threads_per_worker} target_threads={args.workers*args.threads_per_worker} local_difficulty_bits={args.local_difficulty_bits} miner_timeout={args.miner_timeout} challenge_attempts={args.challenge_attempts} challenge_base_sleep={args.challenge_base_sleep} mint_attempts={args.mint_attempts} mint_base_sleep={args.mint_base_sleep} error_sleep={args.error_sleep_min}-{args.error_sleep_max} error_log_every={args.error_log_every} pow=sha256(nonce_prefix||uint64_le(solution_nonce))')
    threads = []
    rt = threading.Thread(target=reporter, args=(args.workers, args.threads_per_worker, args.report_interval, args.local_difficulty_bits), daemon=True)
    rt.start()
    for i in range(args.workers):
        t = threading.Thread(target=worker, args=(i, args.threads_per_worker, cookie, args.local_difficulty_bits, args.miner_timeout, args.challenge_attempts, args.challenge_base_sleep, args.mint_attempts, args.mint_base_sleep, args.error_sleep_min, args.error_sleep_max, args.error_log_every), daemon=True)
        t.start()
        threads.append(t)
        time.sleep(args.start_stagger)
    try:
        while not stop.is_set():
            time.sleep(1)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=3)
        log('stopped')

if __name__ == '__main__':
    main()
