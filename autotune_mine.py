#!/usr/bin/env python3
"""
Autotune wrapper for rpow2 mine_pool.py.
Goal: keep local CPU near target without spawning duplicate pools.
Strategy: one mine_pool child at a time; adjust threads_per_worker mostly, and
only restart the child when parameters actually change.
"""
import argparse, os, signal, subprocess, sys, time, threading, re, json
from collections import deque

REPORT_RE = re.compile(r"REPORT workers=(\d+) threads_per_worker=(\d+) target_threads=(\d+) active_miners=(\d+) minted=(\d+) .*?errors=(\d+)")
START_RE = re.compile(r"starting rpow2 pool .*?workers=(\d+) threads_per_worker=(\d+) target_threads=(\d+)")


def ts():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def read_cpu_jiffies():
    with open('/proc/stat', 'r') as f:
        parts = f.readline().split()
    vals = list(map(int, parts[1:]))
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return total, idle


class Tuner:
    def __init__(self, args):
        self.args = args
        self.workers = args.workers
        self.threads = args.threads_per_worker
        self.proc = None
        self.proc_lock = threading.RLock()
        self.stop_flag = False
        self.last_adjust = 0.0
        self.last_cpu = None
        self.cpu_samples = deque(maxlen=max(1, args.cpu_window))
        self.last_report = {}
        self.api_error_events = deque(maxlen=500)
        self.child_started_at = 0.0
        self.child_seq = 0

    def log(self, msg):
        print(f"{ts()} [autotune] {msg}", flush=True)

    def child_cmd(self):
        return [
            sys.executable, './mine_pool.py',
            '--workers', str(self.workers),
            '--threads-per-worker', str(self.threads),
            '--report-interval', str(int(self.args.report_interval)),
        ]

    def start_child(self):
        with self.proc_lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            self.child_seq += 1
            seq = self.child_seq
            self.log(f"starting mine_pool seq={seq} workers={self.workers} threads_per_worker={self.threads} target_threads={self.workers*self.threads}")
            self.child_started_at = time.time()
            self.proc = subprocess.Popen(
                self.child_cmd(), cwd=os.getcwd(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=True,
            )
            threading.Thread(target=self.forward_output, args=(self.proc, seq), daemon=True).start()

    def stop_child(self, reason='restart'):
        with self.proc_lock:
            p = self.proc
            self.proc = None
        if p is None:
            return
        if p.poll() is not None:
            return
        self.log(f"stopping mine_pool pid={p.pid} reason={reason}")
        try:
            os.killpg(p.pid, signal.SIGINT)
        except ProcessLookupError:
            return
        deadline = time.time() + self.args.stop_timeout
        while time.time() < deadline:
            if p.poll() is not None:
                break
            time.sleep(0.2)
        if p.poll() is None:
            self.log(f"mine_pool pid={p.pid} did not exit; SIGTERM")
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.time() + 5
            while time.time() < deadline:
                if p.poll() is not None:
                    break
                time.sleep(0.2)
        if p.poll() is None:
            self.log(f"mine_pool pid={p.pid} did not exit; SIGKILL")
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                p.wait(timeout=5)
            except Exception:
                pass
        else:
            self.log(f"mine_pool pid={p.pid} exited rc={p.returncode}")

    def forward_output(self, proc, seq):
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip('\n')
                print(line, flush=True)
                if ('HTTP 50' in line or 'Gateway Time-out' in line or 'urlopen error' in line or 'timed out' in line or 'Connection reset' in line or 'Temporary failure in name resolution' in line):
                    self.api_error_events.append(time.time())
                m = REPORT_RE.search(line)
                if m:
                    self.last_report = {'pool_workers': int(m.group(1)), 'pool_threads': int(m.group(2)), 'pool_target_threads': int(m.group(3)), 'active_miners': int(m.group(4)), 'minted': int(m.group(5)), 'errors': int(m.group(6)), 'ts': time.time(), 'seq': seq}
                m = START_RE.search(line)
                if m:
                    self.last_report.update({'pool_workers': int(m.group(1)), 'pool_threads': int(m.group(2)), 'pool_target_threads': int(m.group(3))})
        except Exception as e:
            self.log(f"forward_output seq={seq} error={e!r}")
        finally:
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=1)
                except Exception:
                    rc = None
            self.log(f"mine_pool seq={seq} pid={proc.pid} output ended rc={rc}")
            # IMPORTANT: no auto-start here. Main loop is the single owner.

    def cpu_percent(self):
        total, idle = read_cpu_jiffies()
        prev = self.last_cpu
        self.last_cpu = (total, idle)
        if prev is None:
            return None
        dt = total - prev[0]
        didle = idle - prev[1]
        if dt <= 0:
            return None
        return max(0.0, min(100.0, 100.0 * (1.0 - didle / dt)))

    def clamp_params(self, workers, threads):
        workers = max(1, min(int(workers), self.args.max_workers))
        threads = max(1, min(int(threads), self.args.max_threads_per_worker))
        while workers * threads > self.args.max_target_threads and threads > 1:
            threads -= 1
        while workers * threads > self.args.max_target_threads and workers > 1:
            workers -= 1
        return workers, threads

    def api_impaired(self):
        now = time.time()
        recent_errors = sum(1 for t in self.api_error_events if now - t <= self.args.api_error_window)
        active = int(self.last_report.get('active_miners', -1)) if self.last_report else -1
        # During startup give the pool a short chance to fill miners. After that,
        # low active_miners or no REPORT usually means /challenge or /me is unavailable
        # or hanging, so adding CPU threads just causes restarts and more API pressure.
        no_report_after_grace = (now - self.child_started_at >= self.args.startup_grace and active < 0)
        low_active = (now - self.child_started_at >= self.args.startup_grace and active >= 0 and active < max(2, int(self.workers * self.args.low_active_ratio)))
        return recent_errors >= self.args.api_error_threshold or low_active or no_report_after_grace

    def choose_params(self, cpu):
        workers, threads = self.workers, self.threads
        target = self.args.target_cpu
        deadband = self.args.deadband
        if cpu < target - deadband:
            # Raise CPU by increasing per-challenge threads first; this uses fewer API challenges
            # than raising worker count. Bigger boost when far away.
            gap = target - cpu
            if gap > 25:
                threads = int(max(threads + 2, threads * 1.25))
            elif gap > 12:
                threads = int(max(threads + 1, threads * 1.12))
            else:
                threads = threads + 1
            # If threads are already high and still under target, add some workers.
            if threads >= self.args.worker_boost_after_threads and workers < self.args.max_workers:
                workers = int(max(workers + 1, workers * 1.08))
        elif cpu > target + deadband:
            # Back down gently to avoid oscillation.
            if threads > 1:
                threads = max(1, int(threads * 0.88))
            else:
                workers = max(1, int(workers * 0.9))
        return self.clamp_params(workers, threads)

    def status_counts(self):
        # Best-effort count only for observability.
        try:
            out = subprocess.check_output("pgrep -fc 'python3 ./mine_pool.py' || true; pgrep -fc './rpow2_miner|rpow2_miner' || true", shell=True, text=True)
            lines = [x.strip() for x in out.splitlines() if x.strip()]
            return {'mine_pool_count': int(lines[0]) if lines else None, 'miner_count': int(lines[1]) if len(lines) > 1 else None}
        except Exception:
            return {}

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self.request_stop())
        signal.signal(signal.SIGINT, lambda *_: self.request_stop())
        self.start_child()
        while not self.stop_flag:
            time.sleep(self.args.cpu_interval)
            cpu = self.cpu_percent()
            if cpu is None:
                continue
            self.cpu_samples.append(cpu)
            avg_cpu = sum(self.cpu_samples) / len(self.cpu_samples)

            # If child died unexpectedly, restart with current params.
            with self.proc_lock:
                dead = self.proc is None or self.proc.poll() is not None
            if dead:
                self.log("mine_pool is not running; restarting")
                self.start_child()

            now = time.time()
            if now - self.child_started_at < self.args.startup_grace:
                continue
            if now - self.last_adjust < self.args.adjust_interval:
                continue

            impaired = self.api_impaired()
            new_workers, new_threads = self.choose_params(avg_cpu)
            # High-concurrency mode: do not freeze upward tuning just because
            # api.rpow2.com is returning 50x/timeouts. User prefers keeping
            # concurrency high; autotune will still back down if local CPU is too high.
            if avg_cpu < self.args.target_cpu - self.args.deadband and impaired:
                self.log('api impaired, but high_concurrency_mode keeps tuning upward')
            counts = self.status_counts()
            self.log("status " + json.dumps({
                'cpu_avg': round(avg_cpu, 1), 'target': self.args.target_cpu,
                'workers': self.workers, 'threads_per_worker': self.threads,
                'target_threads': self.workers * self.threads,
                'api_impaired': impaired,
                'recent_api_errors': sum(1 for t in self.api_error_events if time.time() - t <= self.args.api_error_window),
                **counts, **self.last_report,
            }, sort_keys=True))
            self.last_adjust = now
            if (new_workers, new_threads) != (self.workers, self.threads):
                old = (self.workers, self.threads, self.workers * self.threads)
                self.workers, self.threads = new_workers, new_threads
                self.log(f"adjust {old} -> {(self.workers, self.threads, self.workers*self.threads)} based_on_cpu_avg={avg_cpu:.1f}")
                self.stop_child(reason='parameter_adjust')
                # Give sockets/processes a short drain window.
                time.sleep(self.args.restart_pause)
                self.start_child()
        self.stop_child(reason='autotune_exit')
        self.log('exited')

    def request_stop(self):
        self.stop_flag = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--workers', type=int, required=True)
    ap.add_argument('--threads-per-worker', type=int, required=True)
    ap.add_argument('--target-cpu', type=float, default=95.0)
    ap.add_argument('--deadband', type=float, default=4.0)
    ap.add_argument('--cpu-interval', type=float, default=5.0)
    ap.add_argument('--cpu-window', type=int, default=3)
    ap.add_argument('--adjust-interval', type=float, default=60.0)
    ap.add_argument('--report-interval', type=int, default=10)
    ap.add_argument('--max-workers', type=int, default=128)
    ap.add_argument('--max-threads-per-worker', type=int, default=64)
    ap.add_argument('--max-target-threads', type=int, default=4096)
    ap.add_argument('--worker-boost-after-threads', type=int, default=24)
    ap.add_argument('--stop-timeout', type=float, default=18.0)
    ap.add_argument('--restart-pause', type=float, default=3.0)
    ap.add_argument('--api-error-window', type=float, default=120.0)
    ap.add_argument('--api-error-threshold', type=int, default=20)
    ap.add_argument('--startup-grace', type=float, default=90.0)
    ap.add_argument('--low-active-ratio', type=float, default=0.25)
    args = ap.parse_args()
    Tuner(args).run()

if __name__ == '__main__':
    main()
