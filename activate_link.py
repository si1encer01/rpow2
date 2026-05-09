#!/usr/bin/env python3
import os, http.cookiejar, json, pathlib, sys, urllib.error, urllib.request
BASE = pathlib.Path(os.environ.get('RPOW2_HOME', pathlib.Path(__file__).resolve().parent))
COOKIE_PATH = BASE / "cookies.txt"
API = "https://api.rpow2.com"
if len(sys.argv) != 2:
    print("usage: activate_link.py '<magic-link-url>'", file=sys.stderr)
    raise SystemExit(2)
url = sys.argv[1]
cj = http.cookiejar.MozillaCookieJar(str(COOKIE_PATH))
try:
    cj.load(ignore_discard=True, ignore_expires=True)
except FileNotFoundError:
    pass
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), urllib.request.HTTPRedirectHandler())
req = urllib.request.Request(url, headers={"user-agent":"rpow2-native-miner/1.0"})
try:
    resp = opener.open(req, timeout=30)
    body = resp.read(500).decode("utf-8", "replace")
    print("activated_status", resp.status)
    print("final_url", resp.geturl())
    if body:
        print("body_prefix", body.replace("\n", " ")[:300])
except urllib.error.HTTPError as e:
    print("activated_status", e.code)
    print(e.read().decode("utf-8", "replace")[:1000])
    raise SystemExit(1)
cj.save(ignore_discard=True, ignore_expires=True)
print("cookies_saved", COOKIE_PATH)
req = urllib.request.Request(API + "/me", headers={"user-agent":"rpow2-native-miner/1.0"})
try:
    resp = opener.open(req, timeout=20)
    data = json.loads(resp.read().decode("utf-8", "replace"))
    cj.save(ignore_discard=True, ignore_expires=True)
    print("me", json.dumps(data, ensure_ascii=False, sort_keys=True))
except Exception as e:
    print("me_check_failed", repr(e))
    raise SystemExit(1)
