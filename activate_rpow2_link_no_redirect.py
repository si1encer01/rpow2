#!/usr/bin/env python3
import os, http.cookiejar, json, pathlib, sys, urllib.request, urllib.error
COOKIE_PATH = os.environ.get('RPOW2_COOKIE_PATH', str(pathlib.Path(__file__).resolve().parent / 'cookies.txt'))
API = 'https://api.rpow2.com'
if len(sys.argv) != 2:
    print("usage: activate_rpow2_link_no_redirect.py '<magic-link-url>'", file=sys.stderr)
    raise SystemExit(2)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
cj = http.cookiejar.MozillaCookieJar(COOKIE_PATH)
try:
    cj.load(ignore_discard=True, ignore_expires=True)
except Exception:
    pass
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), NoRedirect())
req = urllib.request.Request(sys.argv[1], headers={'user-agent':'rpow2-native-miner/1.0'})
try:
    resp = opener.open(req, timeout=30)
    print('verify_status', resp.status)
    print('verify_headers', dict(resp.headers))
    print(resp.read(300).decode('utf-8','replace'))
except urllib.error.HTTPError as e:
    # 3xx with NoRedirect arrives here. CookieProcessor has already extracted Set-Cookie.
    print('verify_status', e.code)
    print('verify_reason', e.reason)
    print('verify_location', e.headers.get('location'))
    print('verify_set_cookie', 'yes' if e.headers.get('set-cookie') else 'no')
    if e.code >= 400:
        print(e.read(500).decode('utf-8','replace'))
        cj.save(ignore_discard=True, ignore_expires=True)
        raise SystemExit(1)
cj.save(ignore_discard=True, ignore_expires=True)
# Verify cookie against API.
opener2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
try:
    r = opener2.open(API + '/me', timeout=20)
    data = json.loads(r.read().decode('utf-8','replace'))
    cj.save(ignore_discard=True, ignore_expires=True)
    print('me_status', r.status)
    print('me', json.dumps(data, ensure_ascii=False, sort_keys=True))
except urllib.error.HTTPError as e:
    print('me_status', e.code)
    print(e.read().decode('utf-8','replace'))
    raise SystemExit(1)
