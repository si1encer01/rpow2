#!/usr/bin/env python3
"""Send RPOW2 using the configured cookies.txt session.

RPOW2 API changed wallet amounts from integer token counts to decimal base units
(1 RPOW = 1_000_000_000 base units). This helper accepts human RPOW amounts
(e.g. 1, 0.5, 50000) and sends amount_base_units to /send.
"""
import os, argparse
import decimal
import http.cookiejar
import json
import sys
import time
import urllib.error
import urllib.request

API = 'https://api.rpow2.com'
COOKIE = os.environ.get('RPOW2_COOKIE_PATH', str(pathlib.Path(__file__).resolve().parent / 'cookies.txt'))
BASE = decimal.Decimal(1_000_000_000)

def parse_amount_base_units(s: str) -> str:
    s = s.strip()
    try:
        d = decimal.Decimal(s)
    except decimal.InvalidOperation:
        raise SystemExit(f'invalid amount: {s!r}')
    if d <= 0:
        raise SystemExit('amount must be > 0')
    q = d * BASE
    if q != q.to_integral_value():
        raise SystemExit('amount supports at most 9 decimal places')
    return str(int(q))

def format_base_units(v) -> str:
    n = int(v)
    whole, frac = divmod(n, 1_000_000_000)
    if frac == 0:
        return str(whole)
    return f'{whole}.{str(frac).zfill(9).rstrip("0")}'

def cookie_header() -> str:
    cj = http.cookiejar.MozillaCookieJar(COOKIE)
    cj.load(ignore_discard=True, ignore_expires=True)
    return '; '.join(f'{c.name}={c.value}' for c in cj)

def api(method: str, path: str, payload=None, timeout=60):
    # Pause/limit miners before large transfers if the API is flaky; this helper
    # only handles the current /send schema.
    headers = {'user-agent': 'rpow2-send/2.0', 'cookie': cookie_header()}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['content-type'] = 'application/json'
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', 'replace')
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace')
        try:
            detail = json.loads(body)
        except Exception:
            detail = body
        raise RuntimeError(f'HTTP {e.code} {path}: {detail}')

def main():
    ap = argparse.ArgumentParser(description='Send RPOW2 tokens')
    ap.add_argument('recipient_email')
    ap.add_argument('amount', help='human RPOW amount, e.g. 1, 0.5, 50000')
    ap.add_argument('--idempotency-key', default=None)
    ap.add_argument('--retries', type=int, default=3)
    ap.add_argument('--round-down-to-unit', type=int, default=0,
                    help='round amount down to a multiple of this base-unit denomination, e.g. 15258')
    args = ap.parse_args()
    amount_base_units = parse_amount_base_units(args.amount)
    if args.round_down_to_unit:
        unit = args.round_down_to_unit
        raw = int(amount_base_units)
        rounded = (raw // unit) * unit
        if rounded <= 0:
            raise SystemExit('rounded amount is 0')
        if rounded != raw:
            print(f'ROUND_DOWN amount_base_units {raw} -> {rounded} ({format_base_units(rounded)} RPOW), unit={unit}')
        amount_base_units = str(rounded)
    idem = args.idempotency_key or f'send-{args.recipient_email}-{amount_base_units}-{int(time.time())}'
    _, me = api('GET', '/me', timeout=30)
    print('BEFORE', json.dumps({
        'email': me.get('email'),
        'balance_rpow': format_base_units(me.get('balance_base_units', '0')),
        'sent_rpow': format_base_units(me.get('sent_base_units', '0')),
        'received_rpow': format_base_units(me.get('received_base_units', '0')),
    }, ensure_ascii=False, sort_keys=True))
    if int(me.get('balance_base_units', '0')) < int(amount_base_units):
        raise SystemExit(f'INSUFFICIENT_LOCAL_CHECK balance={format_base_units(me.get("balance_base_units", "0"))} amount={args.amount}')
    payload = {
        'recipient_email': args.recipient_email,
        'amount_base_units': amount_base_units,
        'idempotency_key': idem,
    }
    last = None
    for i in range(args.retries):
        try:
            st, out = api('POST', '/send', payload, timeout=60)
            print('SEND_STATUS', st)
            print('SEND_RESULT', json.dumps(out, ensure_ascii=False, sort_keys=True))
            break
        except Exception as e:
            last = e
            print('SEND_ATTEMPT_ERROR', i + 1, repr(e), file=sys.stderr)
            if 'EXACT_SUM_REQUIRED' in repr(e):
                print('HINT: amount must be representable by your token denominations. Try --round-down-to-unit 15258 for current mined dust-denomination tokens.', file=sys.stderr)
            if i + 1 >= args.retries:
                raise
            time.sleep(1.5 * (i + 1))
    _, me2 = api('GET', '/me', timeout=30)
    print('AFTER', json.dumps({
        'email': me2.get('email'),
        'balance_rpow': format_base_units(me2.get('balance_base_units', '0')),
        'sent_rpow': format_base_units(me2.get('sent_base_units', '0')),
        'received_rpow': format_base_units(me2.get('received_base_units', '0')),
    }, ensure_ascii=False, sort_keys=True))
    if not out or out.get('ok') is not True:
        raise SystemExit('send response did not include ok=true')
    if str(out.get('transferred_base_units')) != amount_base_units:
        raise SystemExit(f'unexpected transferred_base_units={out.get("transferred_base_units")} expected={amount_base_units}')

if __name__ == '__main__':
    main()
