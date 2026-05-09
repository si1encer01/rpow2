#!/usr/bin/env python3
"""Send the entire current RPOW2 wallet balance to a recipient.

Default is DRY-RUN. Add --execute to actually POST /send.
Uses browser-compatible headers; naked urllib is blocked by Cloudflare (1010).
"""
import argparse
import http.cookiejar
import json
import os
import pathlib
import random
import sys
import time
import uuid
import urllib.error
import urllib.request

API = 'https://api.rpow2.com'
BASE = pathlib.Path(os.environ.get('RPOW2_HOME', pathlib.Path(__file__).resolve().parent))
DEFAULT_COOKIE = BASE / 'cookies.txt'
DEFAULT_RECIPIENT = os.environ.get('RPOW2_DEFAULT_RECIPIENT', '')

BROWSER_HEADERS = {
    'user-agent': os.environ.get(
        'RPOW2_USER_AGENT',
        'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    ),
    'accept': 'application/json, text/plain, */*',
    'accept-language': 'en-US,en;q=0.9',
    'origin': 'https://rpow2.com',
    'referer': 'https://rpow2.com/',
    'sec-fetch-site': 'same-site',
    'sec-fetch-mode': 'cors',
    'sec-fetch-dest': 'empty',
}

TRANSIENT_MARKERS = [
    'HTTP 429', 'HTTP 500', 'HTTP 502', 'HTTP 503', 'HTTP 504',
    'HTTP 520', 'HTTP 522', 'Service Temporarily Unavailable',
    'Bad Gateway', 'Gateway Time-out', 'timed out', 'urlopen error',
    'Remote end closed connection', 'Connection reset by peer',
]

def load_cookie_header(path: pathlib.Path) -> str:
    cj = http.cookiejar.MozillaCookieJar(str(path))
    cj.load(ignore_discard=True, ignore_expires=True)
    return '; '.join(f'{c.name}={c.value}' for c in cj)

def api(method: str, path: str, cookie: str, payload=None, timeout=30):
    headers = dict(BROWSER_HEADERS)
    headers['cookie'] = cookie
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(',', ':')).encode('utf-8')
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
            detail = body[:500]
        raise RuntimeError(f'HTTP {e.code} {path}: {detail}')

def api_retry(method: str, path: str, cookie: str, payload=None, attempts=8, timeout=30, base_sleep=0.8):
    last = None
    for i in range(attempts):
        try:
            return api(method, path, cookie, payload=payload, timeout=timeout)
        except Exception as e:
            last = e
            msg = str(e)
            transient = any(x in msg for x in TRANSIENT_MARKERS)
            if not transient or i == attempts - 1:
                raise
            sleep_s = base_sleep * (2 ** i) * random.uniform(0.75, 1.35)
            print(f'WARN retry {i+1}/{attempts} {method} {path}: {msg}; sleep={sleep_s:.1f}s', file=sys.stderr, flush=True)
            time.sleep(sleep_s)
    raise last

def fmt_units(v) -> str:
    n = int(v)
    sign = '-' if n < 0 else ''
    n = abs(n)
    whole, frac = divmod(n, 1_000_000_000)
    frac_s = f'{frac:09d}'.rstrip('0')
    return f'{sign}{whole}' + (f'.{frac_s}' if frac_s else '')

def main():
    ap = argparse.ArgumentParser(description='Send the entire current RPOW2 balance to a recipient. DRY-RUN by default.')
    ap.add_argument('--recipient', default=DEFAULT_RECIPIENT, required=not bool(DEFAULT_RECIPIENT))
    ap.add_argument('--cookie', default=str(DEFAULT_COOKIE))
    ap.add_argument('--execute', action='store_true', help='actually POST /send; without this only prints the planned transfer')
    ap.add_argument('--attempts', type=int, default=8)
    ap.add_argument('--idempotency-key', default=None)
    args = ap.parse_args()

    cookie = load_cookie_header(pathlib.Path(args.cookie))
    me = api_retry('GET', '/me', cookie, attempts=args.attempts, timeout=30)
    balance = int(me.get('balance_base_units', '0'))
    email = me.get('email', '?')
    if balance <= 0:
        raise SystemExit(f'NO_BALANCE email={email} balance_base_units={balance}')

    idem = args.idempotency_key or str(uuid.uuid4())
    try:
        uuid.UUID(str(idem))
    except Exception:
        raise SystemExit(f'idempotency_key must be a UUID like frontend crypto.randomUUID(); got: {idem!r}. Re-run without --idempotency-key or pass a UUID.')

    payload = {
        'recipient_email': args.recipient,
        'amount_base_units': str(balance),
        'idempotency_key': str(idem),
    }

    print(json.dumps({
        'mode': 'EXECUTE' if args.execute else 'DRY_RUN',
        'from_email': email,
        'recipient_email': args.recipient,
        'amount_rpow': fmt_units(balance),
        'amount_base_units': str(balance),
        'idempotency_key': idem,
    }, ensure_ascii=False, indent=2, sort_keys=True))

    if not args.execute:
        print('DRY_RUN only. To actually send, run:')
        print(f'  python3 ./send_all_rpow2.py --execute --recipient {args.recipient!r} --idempotency-key {idem!r}')
        return

    out = api_retry('POST', '/send', cookie, payload=payload, attempts=args.attempts, timeout=60, base_sleep=1.0)
    print('SEND_RESULT')
    print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))

    # Verify post-send balance. If mining is still running, newly minted dust may appear after this transfer.
    me2 = api_retry('GET', '/me', cookie, attempts=args.attempts, timeout=30)
    print('AFTER')
    print(json.dumps({
        'email': me2.get('email'),
        'balance_rpow': fmt_units(me2.get('balance_base_units', '0')),
        'balance_base_units': me2.get('balance_base_units', '0'),
        'sent_rpow': fmt_units(me2.get('sent_base_units', '0')),
        'sent_base_units': me2.get('sent_base_units', '0'),
    }, ensure_ascii=False, indent=2, sort_keys=True))

if __name__ == '__main__':
    main()
