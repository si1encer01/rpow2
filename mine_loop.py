#!/usr/bin/env python3
import argparse, http.cookiejar, json, os, pathlib, random, signal, subprocess, time, urllib.error, urllib.request

API = "https://api.rpow2.com"
BASE = pathlib.Path(os.environ.get('RPOW2_HOME', pathlib.Path(__file__).resolve().parent))
COOKIE_PATH = BASE / "cookies.txt"
MINER = str(BASE / "rpow2_miner")
# Current rpow2.com/#/mine frontend (2026-05-09):
# /challenge is POST without JSON body; /mint is POST JSON; cookies are sent
# with credentials=include. Mirror browser-ish headers for CDN/API compatibility.
BROWSER_UA = os.environ.get(
    "RPOW2_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
)
BROWSER_HEADERS = {
    "user-agent": BROWSER_UA,
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "origin": "https://rpow2.com",
    "referer": "https://rpow2.com/",
    "sec-fetch-site": "same-site",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}
stop = False
child = None

def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)

def load_opener():
    cj = http.cookiejar.MozillaCookieJar(str(COOKIE_PATH))
    try:
        cj.load(ignore_discard=True, ignore_expires=True)
    except FileNotFoundError:
        pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    return opener, cj

def api(method, path, payload=None, timeout=30):
    opener, cj = load_opener()
    data = None
    headers = dict(BROWSER_HEADERS)
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["content-type"] = "application/json"
    # For empty POSTs like /challenge, match browser fetch(): no body and no content-type.
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            cj.save(ignore_discard=True, ignore_expires=True)
            if resp.status == 204 or not body:
                return None
            return json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(body)
        except Exception:
            detail = {"status": e.code, "body": body[:500]}
        raise RuntimeError(f"HTTP {e.code} {path}: {detail}")


def api_retry(method, path, payload=None, timeout=30, attempts=4, base_sleep=0.5):
    last = None
    for i in range(attempts):
        try:
            return api(method, path, payload=payload, timeout=timeout)
        except Exception as e:
            last = e
            msg = str(e)
            transient = (
                'HTTP 429' in msg or 'HTTP 500' in msg or 'HTTP 502' in msg or
                'HTTP 503' in msg or 'HTTP 504' in msg or 'HTTP 520' in msg or
                'HTTP 522' in msg or 'RATE_LIMITED' in msg or 'Bad Gateway' in msg or
                'Service Temporarily Unavailable' in msg or 'Gateway Time-out' in msg or
                'Connection reset by peer' in msg or 'Connection refused' in msg or
                'UNEXPECTED_EOF' in msg or 'Remote end closed connection' in msg or
                'handshake operation timed out' in msg or
                'Temporary failure in name resolution' in msg or 'urlopen error' in msg or
                'timed out' in msg
            )
            if not transient or i == attempts - 1:
                raise
            time.sleep(base_sleep * (2 ** i) * random.uniform(0.75, 1.35))
    raise last

def handle_signal(signum, frame):
    global stop, child
    stop = True
    log(f"received signal {signum}, stopping")
    if child and child.poll() is None:
        try:
            child.send_signal(signal.SIGINT)
        except Exception:
            pass

def mine_once(threads):
    global child
    ch = api_retry("POST", "/challenge", timeout=30, attempts=4, base_sleep=0.7)
    cid = ch["challenge_id"]
    prefix = ch["nonce_prefix"]
    diff = int(ch["difficulty_bits"])
    log(f"challenge id={cid} diff={diff} prefix={prefix} threads={threads}")
    child = subprocess.Popen([MINER, prefix, str(diff), str(threads)], stdout=subprocess.PIPE, stderr=None, text=True)
    out, _ = child.communicate()
    rc = child.returncode
    child = None
    if rc != 0:
        raise RuntimeError(f"miner exited rc={rc}, stdout={out!r}")
    found_line = None
    for line in out.splitlines():
        if line.startswith("FOUND "):
            found_line = line
    if not found_line:
        raise RuntimeError(f"miner did not return FOUND line, stdout={out!r}")
    _, nonce, hashes, elapsed, rate = found_line.split()[:5]
    log(f"found nonce={nonce} hashes={hashes} elapsed={elapsed}s rate={rate} MH/s; submitting")
    minted = api_retry("POST", "/mint", {"challenge_id": cid, "solution_nonce": nonce}, timeout=45, attempts=10, base_sleep=0.8)
    token = minted.get("token", {}) if isinstance(minted, dict) else {}
    log(f"mint ok token_id={token.get('id', '?')}")
    try:
        me = api_retry("GET", "/me", attempts=5, timeout=20, base_sleep=1.0)
        log(f"wallet email={me.get('email')} balance={me.get('balance_base_units', me.get('balance'))}")
    except Exception as e:
        log(f"me check failed after mint: {e}")

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--threads", type=int, default=int(os.environ.get("RPOW2_THREADS", os.cpu_count() or 1)))
    p.add_argument("--sleep-on-error", type=int, default=10)
    args = p.parse_args()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    log(f"starting rpow2 native loop threads={args.threads} pow=sha256(nonce_prefix||uint64_le(solution_nonce))")
    me = api_retry("GET", "/me", attempts=5, timeout=20, base_sleep=1.0)
    log(f"authenticated email={me.get('email')} balance={me.get('balance_base_units', me.get('balance'))}")
    while not stop:
        try:
            mine_once(args.threads)
        except Exception as e:
            if stop:
                break
            log(f"ERROR {e}")
            time.sleep(args.sleep_on_error)
    log("stopped")

if __name__ == "__main__":
    main()
