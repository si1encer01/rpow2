#!/usr/bin/env python3
import os, argparse
import http.cookiejar
import json
import pathlib
import random
import time
import urllib.error
import urllib.request

API = 'https://api.rpow2.com'
DEFAULT_COOKIE_PATH = pathlib.Path(os.environ.get('RPOW2_COOKIE_PATH', pathlib.Path(__file__).resolve().parent / 'cookies.txt'))

BROWSER_HEADERS = {
    'accept': 'application/json, text/plain, */*',
    'accept-language': 'en-US,en;q=0.9',
    'origin': 'https://rpow2.com',
    'referer': 'https://rpow2.com/',
    'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
    'sec-fetch-site': 'same-site',
    'sec-fetch-mode': 'cors',
    'sec-fetch-dest': 'empty',
}

def load_cookie_header(path: pathlib.Path) -> str:
    cj = http.cookiejar.MozillaCookieJar(str(path))
    cj.load(ignore_discard=True, ignore_expires=True)
    return '; '.join(f'{c.name}={c.value}' for c in cj)

def request_json(method: str, path: str, cookie: str, payload=None, timeout=20):
    data = None
    headers = dict(BROWSER_HEADERS)
    headers['cookie'] = cookie
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['content-type'] = 'application/json'
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode('utf-8', 'replace')
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'replace')
        try:
            detail = json.loads(raw)
        except Exception:
            detail = raw[:300]
        raise RuntimeError(f'HTTP {e.code} {path}: {detail}')

def request_retry(method, path, cookie, payload=None, attempts=8, timeout=20, base_sleep=0.8):
    last = None
    for i in range(attempts):
        try:
            return request_json(method, path, cookie, payload=payload, timeout=timeout)
        except Exception as e:
            last = e
            s = str(e)
            transient = any(x in s for x in [
                'HTTP 429', 'HTTP 500', 'HTTP 502', 'HTTP 503', 'HTTP 504',
                'HTTP 520', 'HTTP 522', 'Service Temporarily Unavailable',
                'Bad Gateway', 'Gateway Time-out', 'timed out', 'urlopen error',
                'Remote end closed connection', 'Connection reset by peer',
            ])
            if not transient or i == attempts - 1:
                raise
            sleep = base_sleep * (2 ** i) * random.uniform(0.75, 1.35)
            print(f'WARN retry {i+1}/{attempts} after {s}; sleep={sleep:.1f}s', flush=True)
            time.sleep(sleep)
    raise last

def fmt_units(v):
    if v is None:
        return '?'
    n = int(v)
    sign = '-' if n < 0 else ''
    n = abs(n)
    whole, frac = divmod(n, 1_000_000_000)
    frac_s = f'{frac:09d}'.rstrip('0')
    return f'{sign}{whole}' + (f'.{frac_s}' if frac_s else '')

def main():
    ap = argparse.ArgumentParser(description='Show rpow2 account balance using browser-compatible API headers.')
    ap.add_argument('--cookie', default=str(DEFAULT_COOKIE_PATH))
    ap.add_argument('--json', action='store_true', help='print raw /me JSON')
    ap.add_argument('--with-ledger', action='store_true', help='also print /ledger summary')
    args = ap.parse_args()

    cookie = load_cookie_header(pathlib.Path(args.cookie))
    me = request_retry('GET', '/me', cookie)
    if args.json:
        print(json.dumps(me, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f'email: {me.get("email", "?")}')
        for key, label in [
            ('balance_base_units', 'balance'),
            ('minted_base_units', 'minted_total'),
            ('sent_base_units', 'sent'),
            ('received_base_units', 'received'),
            ('daily_minted_base_units', 'daily_minted'),
            ('daily_remaining_base_units', 'daily_remaining'),
            ('daily_mint_cap_base_units', 'daily_cap'),
        ]:
            if key in me:
                print(f'{label}: {fmt_units(me[key])} RPOW ({me[key]} base_units)')

    if args.with_ledger:
        ledger = request_retry('GET', '/ledger', cookie)
        print('--- ledger ---')
        for key in ['current_difficulty_bits', 'current_reward_base_units', 'next_reward_base_units', 'base_units_to_next_halving', 'is_capped']:
            if key in ledger:
                val = ledger[key]
                if key.endswith('_base_units'):
                    print(f'{key}: {fmt_units(val)} RPOW ({val} base_units)')
                else:
                    print(f'{key}: {val}')

if __name__ == '__main__':
    main()
