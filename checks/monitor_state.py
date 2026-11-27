#!/usr/bin/env python3
"""wire-monitor state machine. Run as: python3 -I monitor_state.py ...

    run --mode light|full|e2e --measure FILE [--now EPOCH]
    selftest

Reads a measurement file written by monitor.sh, evaluates each key against its threshold, compares
with the stored status in $MONITOR_STATE_DIR/state.json and sends ONE ntfy message per run covering
every transition (PASS->FAIL, FAIL->PASS, daily reminder). Messages are built only from validated key
names, fixed wording and numbers: nothing from check output, hosts, addresses or pod names.

Light mode also keeps $MONITOR_STATE_DIR/pod-restarts.json (container -> restartCount from the previous
run) to detect restart storms. It is a separate file so state.json holds only key -> status entries, and
its pod names stay on the host: only the counted numbers reach a message.
"""
import argparse
import calendar
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from fractions import Fraction

KEY_RE = re.compile(r'^(disk|mem|swap|backup|pods|bridge|sync|monitor-error|(layer|daily):[a-z][a-z0-9-]{0,20})$')
GROUP_ORDER = ('FAIL', 'STILL FAILING', 'RECOVERED')
GROUP_TAG = {'FAIL': 'warning', 'STILL FAILING': 'hourglass', 'RECOVERED': 'white_check_mark'}

Result = namedtuple('Result', 'ok short body')


def _frac(name, default, env=None):
    raw = (os.environ if env is None else env).get(name, '').strip() or str(default)
    try:
        return Fraction(raw)
    except (ValueError, ZeroDivisionError):
        raise SystemExit('bad value for %s' % name)


def thresholds(env=None):
    """Thresholds, overridable through the environment (exact arithmetic, no float rounding)."""
    return {
        'disk_min_free_pct': _frac('DISK_MIN_FREE_PCT', 15, env),
        'mem_min_avail_mb': _frac('MEM_MIN_AVAIL_MB', 500, env),
        'swap_max_used_pct': _frac('SWAP_MAX_USED_PCT', 75, env),
        'backup_max_age_h': _frac('BACKUP_MAX_AGE_H', 26, env),
        'oom_window_min': _frac('OOM_WINDOW_MIN', 30, env),
        # new container restarts since the previous light run: summed over all containers, and on one container
        'pod_max_restart_delta': _frac('POD_MAX_RESTART_DELTA', 5, env),
        'pod_max_restart_single': _frac('POD_MAX_RESTART_SINGLE', 3, env),
        'sync_max_errors': _frac('SYNC_MAX_ERRORS', 0, env),
        'sync_max_age_min': _frac('SYNC_MAX_AGE_MIN', 30, env),
        'remind_after_s': _frac('REMIND_AFTER_S', 86400, env),
    }


def fmt(x):
    x = Fraction(x)
    return str(x.numerator) if x.denominator == 1 else '%g' % float(x)


# ---------------------------------------------------------------- evaluation

def evaluate_disk(m, th):
    used, avail = m.get('disk_used_b'), m.get('disk_avail_b')
    if not isinstance(used, int) or not isinstance(avail, int) or used + avail <= 0:
        return Result(False, 'unavailable', 'disk: measurement unavailable')
    total = used + avail
    pct = 100.0 * avail / total
    low = avail * 100 < th['disk_min_free_pct'] * total  # strict: exactly the minimum passes
    return Result(not low, '%.1f%% free' % pct,
                  'disk: %.1f%% free (min %s%%)' % (pct, fmt(th['disk_min_free_pct'])))


def _int(m, k):
    v = m.get(k)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def evaluate_mem(m, th):
    kb = _int(m, 'mem_avail_kb')
    if kb is None:
        return Result(False, 'unavailable', 'mem: measurement unavailable')
    mb = Fraction(kb, 1024)
    low = mb < th['mem_min_avail_mb']  # strict: exactly the minimum passes
    return Result(not low, '%d MB available' % (kb // 1024),
                  'mem: %d MB available (min %s MB)' % (kb // 1024, fmt(th['mem_min_avail_mb'])))


def evaluate_swap(m, th):
    total, free = _int(m, 'swap_total_kb'), _int(m, 'swap_free_kb')
    if total is None or free is None or total < 0 or free < 0 or free > total:
        return Result(False, 'unavailable', 'swap: measurement unavailable')
    if total == 0:
        return Result(True, 'no swap', 'swap: no swap configured')
    used = total - free
    high = used * 100 > th['swap_max_used_pct'] * total  # strict: exactly the maximum passes
    pct = 100.0 * used / total
    return Result(not high, '%.1f%% used' % pct,
                  'swap: %.1f%% used (max %s%%)' % (pct, fmt(th['swap_max_used_pct'])))


def evaluate_backup(m, now, th):
    mt = _int(m, 'backup_mtime')
    if mt is None:
        return Result(False, 'missing', 'backup: no completed backup found')
    age = now - mt
    old = age > th['backup_max_age_h'] * 3600  # strict: exactly the maximum passes
    h = age / 3600.0
    if m.get('backup_ok') is False:  # absent (older measure files) counts as complete
        return Result(False, '%.1f h old, incomplete' % h, 'backup: newest backup is missing required archives or empty')
    return Result(not old, '%.1f h old' % h, 'backup: newest is %.1f h old (max %s h)' % (h, fmt(th['backup_max_age_h'])))


def _ts(s):
    try:
        return calendar.timegm(time.strptime(s[:19], '%Y-%m-%dT%H:%M:%S'))
    except (TypeError, ValueError):
        return None


def pod_restart_counts(pods):
    """kubectl pod list -> {'ns/pod/container': restartCount}; init containers as 'ns/pod/init:container'."""
    out = {}
    for pod in pods.get('items') or []:
        meta, st = pod.get('metadata') or {}, pod.get('status') or {}
        base = '%s/%s/' % (meta.get('namespace'), meta.get('name'))
        for field, pre in (('containerStatuses', ''), ('initContainerStatuses', 'init:')):
            for cs in st.get(field) or []:
                n = cs.get('restartCount')
                if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                    out[base + pre + str(cs.get('name'))] = n
    return out


def restart_deltas(prev, cur):
    """(sum of the new restarts, largest count on one container) between two snapshots. A container the
    previous snapshot does not know sets its baseline, and a count that went down (new pod, same name)
    is not a restart. No previous snapshot at all: (0, 0), the first run only records."""
    total = worst = 0
    for key, n in cur.items():
        before = (prev or {}).get(key)
        if isinstance(before, int) and n > before:
            total += n - before
            worst = max(worst, n - before)
    return total, worst


def load_restarts(path):
    """Previous snapshot, or None when there is none or it is unusable (then this run sets the baseline)."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {k: v for k, v in data.items() if isinstance(v, int) and not isinstance(v, bool)}


def evaluate_pods(m, now, th):
    pods = m.get('pods')
    if m.get('pods_rc') != 0 or not isinstance(pods, dict) or not isinstance(pods.get('items'), list):
        return Result(False, 'kubectl unavailable', 'pods: kubectl unavailable or returned no usable answer')
    items = pods['items']
    if not items:
        return Result(False, 'no pods', 'pods: no pods found')
    window = th['oom_window_min'] * 60
    crash = oom = 0
    for pod in items:
        st = pod.get('status') or {}
        for cs in (st.get('containerStatuses') or []) + (st.get('initContainerStatuses') or []):
            cur, last = (cs.get('state') or {}), (cs.get('lastState') or {})
            if (cur.get('waiting') or {}).get('reason') == 'CrashLoopBackOff':
                crash += 1
            for term in (cur.get('terminated'), last.get('terminated')):
                if isinstance(term, dict) and term.get('reason') == 'OOMKilled':
                    fin = _ts(term.get('finishedAt'))
                    if fin is not None and now - fin <= window:  # strict: older than the window passes
                        oom += 1
                        break
    # restart storm: run() fills these from the previous snapshot; absent means no baseline yet
    new, worst = _int(m, 'pod_restart_total') or 0, _int(m, 'pod_restart_max') or 0
    storm = new >= th['pod_max_restart_delta'] or worst >= th['pod_max_restart_single']
    bad = crash or oom or storm
    return Result(not bad, '%d pods, %d crash-looping, %d oom-killed, %d new restarts' % (len(items), crash, oom, new),
                  'pods: %d crash-looping, %d OOM-killed in the last %s min, %d new container restarts since the '
                  'previous run, at most %d on one container (of %d pods)'
                  % (crash, oom, fmt(th['oom_window_min']), new, worst, len(items)))


def evaluate_bridge(m):
    """Telegram bridge: PASS when it is not installed; FAIL when installed and a component is not running."""
    if m.get('bridge_enabled') is not True:
        return Result(True, 'not installed', 'bridge: not installed')
    if m.get('bridge_ok') is True:
        return Result(True, 'running', 'bridge: both components running')
    return Result(False, 'component down', 'bridge: a bridge component is not running')


def evaluate_sync(m, th):
    """Directory sync job (optional): PASS when it is not configured; FAIL on recent error lines in its log or when no
    run completed lately (sync_age_s: seconds since the last completed run, below 0 for never)."""
    if m.get('sync_enabled') is not True:
        return Result(True, 'not configured', 'sync: not configured')
    errs, age, win = _int(m, 'sync_errors'), _int(m, 'sync_age_s'), _int(m, 'sync_window_min')
    if errs is None:
        return Result(False, 'unavailable', 'sync: measurement unavailable')
    if errs > th['sync_max_errors']:  # strict: exactly the maximum passes
        return Result(False, '%d recent errors' % errs, 'sync: %d error lines in the sync log%s (details in '
                      'logs/wire-sync.log on the host)' % (errs, '' if win is None else ' in the last %d min' % win))
    if age is not None and (age < 0 or age > th['sync_max_age_min'] * 60):  # absent: not measured, not judged
        short = 'never completed' if age < 0 else 'last run %d min ago' % (age // 60)
        return Result(False, short, 'sync: no completed sync run in the last %s min' % fmt(th['sync_max_age_min']))
    return Result(True, '%d recent errors' % errs, 'sync: %d recent error lines' % errs)


def evaluate_light(measure, now, th):
    """Return {key: Result} for the light-mode keys (bridge and sync pass when they are not installed)."""
    return {'disk': evaluate_disk(measure, th), 'mem': evaluate_mem(measure, th),
            'swap': evaluate_swap(measure, th), 'backup': evaluate_backup(measure, now, th),
            'pods': evaluate_pods(measure, now, th), 'bridge': evaluate_bridge(measure),
            'sync': evaluate_sync(measure, th)}


def evaluate_layers(mode, rcs):
    """Layer exit codes -> {key: Result}; full mode uses layer:NAME, e2e mode daily:NAME (rc 0 passes)."""
    prefix = {'full': 'layer', 'e2e': 'daily'}[mode]
    out = {}
    for name, rc in rcs.items():
        key = '%s:%s' % (prefix, name)
        if not KEY_RE.match(key):
            raise ValueError('invalid key name: %r' % key)
        ok = rc == 0
        out[key] = Result(ok, 'rc %s' % rc,
                          '%s: check layer failed (details in logs/monitor-last-fail-%s.log on the host)' % (key, mode))
    return out


# ---------------------------------------------------------------- state machine

def compose(transitions):
    """transitions: list of {'group','key','body'} -> (title, priority, tags, body)."""
    groups = {}
    for t in transitions:
        groups.setdefault(t['group'], []).append(t)
    parts, lines, tags = [], [], []
    for g in GROUP_ORDER:
        if g not in groups:
            continue
        items = sorted(groups[g], key=lambda t: t['key'])
        parts.append('%s %s' % (g, ', '.join(t['key'] for t in items)))
        lines.extend(t['body'] for t in items)
        tags.append(GROUP_TAG[g])
    prio = 'high' if 'FAIL' in groups else ('default' if 'STILL FAILING' in groups else 'low')
    return 'wire-monitor: ' + '; '.join(parts), prio, ','.join(tags), '\n'.join(lines)


def step(state, results, now, send, remind_after=86400):
    """Apply one run's results to state (a dict, mutated). send(title, prio, tags, body) -> bool.
    Returns the log lines. One message per run; when it cannot be delivered no transition is stored."""
    log, trans = [], []
    for key in sorted(results):
        if not KEY_RE.match(key):
            raise ValueError('invalid key name: %r' % key)
        res = results[key]
        log.append('%s %s %s' % (key, 'PASS' if res.ok else 'FAIL', res.short))
        s = state.get(key)
        if s is None and res.ok:
            state[key] = {'status': 'PASS', 'since': now, 'last_alert': 0}
            continue
        s = s or {'status': 'PASS', 'since': now, 'last_alert': 0}
        if not res.ok and s['status'] != 'FAIL':
            trans.append({'group': 'FAIL', 'key': key, 'body': res.body,
                          'new': {'status': 'FAIL', 'since': now, 'last_alert': now}})
        elif not res.ok and now - s['last_alert'] >= remind_after:
            trans.append({'group': 'STILL FAILING', 'key': key, 'body': res.body,
                          'new': dict(s, last_alert=now)})
        elif res.ok and s['status'] == 'FAIL':
            trans.append({'group': 'RECOVERED', 'key': key,
                          'body': '%s: recovered after %d min' % (key, max(0, now - s['since']) // 60),
                          'new': {'status': 'PASS', 'since': now, 'last_alert': 0}})
    if not trans:
        return log
    title, prio, tags, body = compose(trans)
    if send(title, prio, tags, body):
        for t in trans:
            state[t['key']] = t['new']
            log.append(('RECOVERED %s' if t['group'] == 'RECOVERED' else 'ALERT ' + t['group'] + ' %s') % t['key'])
    else:
        for t in trans:
            log.append('ALERT-DELIVERY-FAILED %s %s' % (t['group'], t['key']))
    return log


# ---------------------------------------------------------------- files, lock, sender

class StateLock:
    """Exclusive fcntl lock on state.lock; waits up to `wait` seconds."""

    def __init__(self, state_dir, wait=120):
        self.path, self.wait, self.fd = os.path.join(state_dir, 'state.lock'), wait, None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() >= deadline:
                    raise SystemExit('state lock busy for %ds' % self.wait)
                time.sleep(0.5)

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def _atomic_write(path, text):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_state(state_dir, log):
    path = os.path.join(state_dir, 'state.json')
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError('not an object')
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        os.replace(path, path + '.corrupt')
        log.append('state.json unreadable; moved to state.json.corrupt, starting fresh')
        return {}


def write_status(state_dir, mode, now, state):
    lines = ['last_run=%d mode=%s' % (now, mode)]
    for key in sorted(state):
        s = state[key]
        lines.append('key=%s status=%s since=%d' % (key, s['status'], s['since']))
    _atomic_write(os.path.join(state_dir, 'status'), '\n'.join(lines) + '\n')


def make_sender(log):
    cmd = shlex.split(os.environ.get('MONITOR_NOTIFY_CMD') or
                      os.path.join(os.path.dirname(os.path.abspath(__file__)), 'notify.sh'))

    def send(title, prio, tags, body):
        try:
            p = subprocess.run(cmd + [title, prio, tags], input=body.encode(), timeout=60,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return p.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return send


# ---------------------------------------------------------------- run

def load_measure(path):
    with open(path) as f:
        return json.load(f)


def build_results(mode, measure, now, th):
    if mode == 'light':
        return evaluate_light(measure, now, th)
    layers = measure.get('layers')
    if not isinstance(layers, dict):
        raise ValueError('measure file has no layers object')
    return evaluate_layers(mode, layers)


def run(mode, measure_path, now, state_dir, send, th=None):
    th = th or thresholds()
    measure = load_measure(measure_path)
    restarts, snap = None, os.path.join(state_dir, 'pod-restarts.json')
    if mode == 'light':
        try:  # the single kubectl answer sits next to the state; monitor.sh removes it after the run
            with open(os.path.join(state_dir, 'pods.json')) as f:
                measure['pods'] = json.load(f)
        except (OSError, ValueError):
            measure['pods'] = None
        pods = measure['pods']
        if measure.get('pods_rc') == 0 and isinstance(pods, dict) and isinstance(pods.get('items'), list):
            restarts = pod_restart_counts(pods)  # stays None when kubectl gave no answer: baseline kept
            measure['pod_restart_total'], measure['pod_restart_max'] = restart_deltas(load_restarts(snap), restarts)
    results = build_results(mode, measure, now, th)
    log = []
    with StateLock(state_dir):
        state = load_state(state_dir, log)
        log.extend(step(state, results, now, send, int(th['remind_after_s'])))
        _atomic_write(os.path.join(state_dir, 'state.json'), json.dumps(state, sort_keys=True, indent=1) + '\n')
        write_status(state_dir, mode, now, state)
        # Move the restart baseline only once this run's verdict is stored: after a failed delivery the
        # old baseline stays, so the next run sees the same restarts again and retries the alert.
        if restarts is not None and (results['pods'].ok or (state.get('pods') or {}).get('status') == 'FAIL'):
            _atomic_write(snap, json.dumps(restarts, sort_keys=True, indent=1) + '\n')
    return log


def main(argv):
    ap = argparse.ArgumentParser(prog='monitor_state.py')
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--mode', choices=('light', 'full', 'e2e'), required=True)
    r.add_argument('--measure', required=True)
    r.add_argument('--now', type=int)
    sub.add_parser('selftest')
    args = ap.parse_args(argv)
    if args.cmd == 'selftest':
        return selftest()
    state_dir = os.environ.get('MONITOR_STATE_DIR')
    if not state_dir:
        raise SystemExit('MONITOR_STATE_DIR is not set')
    now = args.now if args.now is not None else int(os.environ.get('MONITOR_NOW') or time.time())
    log = []
    for line in run(args.mode, args.measure, now, state_dir, make_sender(log)):
        print(line)
    return 0


def selftest():
    """Fake clock, temp state dir, in-process stub sender. Prints 'ok NAME' / 'FAIL NAME' per case."""
    import shutil
    import socket
    import tempfile as tf

    th = thresholds({})  # defaults, whatever the environment says
    H = 3600
    NOW = 1_800_000_000
    cases = []

    def case(name, cond, detail=''):
        cases.append((name, bool(cond)))
        print('%s %s%s' % ('ok' if cond else 'FAIL', name, '' if cond else (' (%s)' % (detail,) if detail else '')))

    class Stub:
        def __init__(self, ok=True):
            self.ok, self.sent = ok, []

        def __call__(self, title, prio, tags, body):
            self.sent.append((title, prio, tags, body))
            return self.ok

    def disk(pct_free):  # pct_free in tenths of a percent, exact integers
        return {'disk_used_b': 1000 - pct_free, 'disk_avail_b': pct_free}

    PASS_DISK = {'disk': Result(True, 'x', 'disk: ok')}
    FAIL_DISK = {'disk': Result(False, 'x', 'disk: 10.0% free (min 15%)')}

    # --- state machine
    st, snd = {}, Stub()
    step(st, PASS_DISK, NOW, snd)
    case('first-run-all-pass-sends-nothing', not snd.sent and st['disk']['status'] == 'PASS')
    log = step(st, FAIL_DISK, NOW + H, snd)
    case('pass-to-fail-sends-one-message', len(snd.sent) == 1 and snd.sent[0][0] == 'wire-monitor: FAIL disk'
         and snd.sent[0][1] == 'high' and 'ALERT FAIL disk' in log)
    n = len(snd.sent)
    step(st, FAIL_DISK, NOW + 2 * H, snd)
    case('still-failing-one-hour-later-is-silent', len(snd.sent) == n)
    step(st, FAIL_DISK, NOW + H + 25 * H, snd)
    case('reminder-25h-after-alert', len(snd.sent) == n + 1 and snd.sent[-1][0] == 'wire-monitor: STILL FAILING disk'
         and snd.sent[-1][1] == 'default' and snd.sent[-1][2] == 'hourglass')
    n = len(snd.sent)
    log = step(st, PASS_DISK, NOW + 27 * H, snd)
    case('recovery-sends-recovered', len(snd.sent) == n + 1 and snd.sent[-1][0] == 'wire-monitor: RECOVERED disk'
         and snd.sent[-1][1] == 'low' and 'RECOVERED disk' in log and st['disk']['status'] == 'PASS')

    st, bad = {'disk': {'status': 'PASS', 'since': NOW, 'last_alert': 0}}, Stub(ok=False)
    log = step(st, FAIL_DISK, NOW + H, bad)
    case('failed-delivery-keeps-state', st['disk']['status'] == 'PASS' and any('ALERT-DELIVERY-FAILED' in l for l in log))
    good = Stub()
    step(st, FAIL_DISK, NOW + 2 * H, good)
    case('next-run-retries-after-failed-delivery', len(good.sent) == 1 and st['disk']['status'] == 'FAIL')

    # --- boundaries (strict: the threshold value itself passes)
    case('disk-15pct-free-passes', evaluate_disk(disk(150), th).ok)
    case('disk-14.9pct-free-fails', not evaluate_disk(disk(149), th).ok)
    case('mem-500mb-passes', evaluate_mem({'mem_avail_kb': 500 * 1024}, th).ok)
    case('mem-499mb-fails', not evaluate_mem({'mem_avail_kb': 499 * 1024}, th).ok)
    case('swap-75pct-used-passes', evaluate_swap({'swap_total_kb': 1000, 'swap_free_kb': 250}, th).ok)
    case('swap-75.1pct-used-fails', not evaluate_swap({'swap_total_kb': 1000, 'swap_free_kb': 249}, th).ok)
    case('swap-total-0-passes', evaluate_swap({'swap_total_kb': 0, 'swap_free_kb': 0}, th).ok)
    case('backup-age-26h-passes', evaluate_backup({'backup_mtime': NOW - 26 * H}, NOW, th).ok)
    case('backup-age-26h-plus-1s-fails', not evaluate_backup({'backup_mtime': NOW - 26 * H - 1}, NOW, th).ok)
    case('backup-missing-fails', not evaluate_backup({'backup_mtime': None}, NOW, th).ok)
    r = evaluate_backup({'backup_mtime': NOW - H, 'backup_ok': False}, NOW, th)
    case('backup-missing-archive-fails', not r.ok and 'missing required archives' in r.body, r)
    case('backup-complete-or-unreported-passes', evaluate_backup({'backup_mtime': NOW - H, 'backup_ok': True}, NOW, th).ok
         and evaluate_backup({'backup_mtime': NOW - H}, NOW, th).ok
         and evaluate_backup({'backup_mtime': NOW - H, 'backup_ok': None}, NOW, th).ok)

    # --- pods
    def pod(waiting=None, term_reason=None, finished=None, ns='default', name='p', restarts=0):
        cs = {'name': 'c', 'restartCount': restarts, 'state': {}, 'lastState': {}}
        if waiting:
            cs['state'] = {'waiting': {'reason': waiting}}
        if term_reason:
            cs['lastState'] = {'terminated': {'reason': term_reason, 'finishedAt': finished}}
        return {'metadata': {'name': name, 'namespace': ns}, 'status': {'containerStatuses': [cs]}}

    def iso(t):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))

    ok_pods = {'items': [pod()]}
    case('pods-healthy-passes', evaluate_pods({'pods_rc': 0, 'pods': ok_pods}, NOW, th).ok)
    case('pods-kubectl-error-fails', not evaluate_pods({'pods_rc': 1, 'pods': None}, NOW, th).ok)
    case('pods-zero-pods-fails', not evaluate_pods({'pods_rc': 0, 'pods': {'items': []}}, NOW, th).ok)
    case('pods-crashloop-fails', not evaluate_pods({'pods_rc': 0, 'pods': {'items': [pod('CrashLoopBackOff')]}}, NOW, th).ok)
    case('pods-oom-31-min-ago-passes', evaluate_pods(
        {'pods_rc': 0, 'pods': {'items': [pod(None, 'OOMKilled', iso(NOW - 31 * 60))]}}, NOW, th).ok)
    case('pods-oom-5-min-ago-fails', not evaluate_pods(
        {'pods_rc': 0, 'pods': {'items': [pod(None, 'OOMKilled', iso(NOW - 5 * 60))]}}, NOW, th).ok)

    # --- pod restart storm (new restarts since the previous light run)
    def counts(*ns):
        return pod_restart_counts({'items': [pod(name='p%d' % i, restarts=n) for i, n in enumerate(ns)]})

    def storm(total, worst):
        return evaluate_pods({'pods_rc': 0, 'pods': ok_pods, 'pod_restart_total': total, 'pod_restart_max': worst}, NOW, th)

    case('restarts-counted-per-container', counts(7, 0) == {'default/p0/c': 7, 'default/p1/c': 0}, counts(7, 0))
    case('restarts-first-run-sets-baseline', restart_deltas(None, counts(40, 9)) == (0, 0))
    case('restarts-delta-sums-increases-only', restart_deltas(counts(1, 5, 9), counts(3, 6, 2)) == (3, 2))
    case('restarts-unknown-container-sets-baseline', restart_deltas(counts(1), counts(1, 50)) == (0, 0))
    case('restarts-4-total-passes', storm(4, 1).ok)
    case('restarts-5-total-fails', not storm(5, 1).ok and '5 new container restarts' in storm(5, 1).body)
    case('restarts-2-on-one-container-passes', storm(2, 2).ok)
    case('restarts-3-on-one-container-fails', not storm(3, 3).ok)

    # --- bridge and sync
    case('bridge-not-installed-passes', evaluate_bridge({}).ok and evaluate_bridge({'bridge_enabled': False, 'bridge_ok': False}).ok)
    case('bridge-running-passes', evaluate_bridge({'bridge_enabled': True, 'bridge_ok': True}).ok)
    case('bridge-component-down-fails', not evaluate_bridge({'bridge_enabled': True, 'bridge_ok': False}).ok
         and not evaluate_bridge({'bridge_enabled': True}).ok)
    case('sync-not-configured-passes', evaluate_sync({}, th).ok and evaluate_sync({'sync_enabled': False, 'sync_errors': 9}, th).ok)
    case('sync-clean-passes', evaluate_sync({'sync_enabled': True, 'sync_errors': 0}, th).ok
         and evaluate_sync({'sync_enabled': True, 'sync_errors': 0, 'sync_age_s': 30 * 60}, th).ok)
    r = evaluate_sync({'sync_enabled': True, 'sync_errors': 2, 'sync_age_s': 60, 'sync_window_min': 30}, th)
    case('sync-recent-errors-fail', not r.ok and r.body.startswith('sync: 2 error lines in the sync log in the last 30 min'), r)
    case('sync-stale-or-never-run-fails', not evaluate_sync({'sync_enabled': True, 'sync_errors': 0, 'sync_age_s': 30 * 60 + 1}, th).ok
         and not evaluate_sync({'sync_enabled': True, 'sync_errors': 0, 'sync_age_s': -1}, th).ok)
    case('sync-enabled-without-count-fails', not evaluate_sync({'sync_enabled': True}, th).ok)

    # --- layers, daily keys, batching
    st, snd = {}, Stub()
    step(st, evaluate_layers('e2e', {'wire': 1}), NOW, snd)
    step(st, evaluate_layers('full', {'wire': 0}), NOW + H, snd)
    case('daily-fail-stays-fail-after-layer-pass', st['daily:wire']['status'] == 'FAIL' and st['layer:wire']['status'] == 'PASS'
         and len(snd.sent) == 1)
    case('layer-keys-reject-invalid-names', _raises(lambda: evaluate_layers('full', {'Bad Name': 1})))
    case('layer-alert-names-the-kept-failure-log',
         'logs/monitor-last-fail-full.log' in evaluate_layers('full', {'wire': 1})['layer:wire'].body
         and 'logs/monitor-last-fail-e2e.log' in evaluate_layers('e2e', {'wire': 1})['daily:wire'].body)

    st = {'layer:b': {'status': 'FAIL', 'since': NOW, 'last_alert': NOW}, 'mem': {'status': 'PASS', 'since': NOW, 'last_alert': 0}}
    snd = Stub()
    step(st, {'layer:b': Result(True, 'ok', ''), 'pods': Result(False, 'x', 'pods: bad'), 'disk': Result(False, 'x', 'disk: bad'),
              'mem': Result(True, 'ok', '')}, NOW + H, snd)
    case('batching-one-message-sorted-fail-before-recovered', len(snd.sent) == 1
         and snd.sent[0][0] == 'wire-monitor: FAIL disk, pods; RECOVERED layer:b' and snd.sent[0][1] == 'high', snd.sent)

    # --- privacy: the site's own domain and tailnet IP (site.env, exported by monitor.sh) must never reach a message
    secrets = [os.environ.get('TS_DOMAIN') or 'example-tailnet.ts.net', os.environ.get('TS_IP') or '100.64.0.1',
               socket.gethostname(), 'E2E Team 123']
    hostile = {'items': [{'metadata': {'name': secrets[3] + secrets[2], 'namespace': secrets[0]},
                          'status': {'containerStatuses': [{'image': secrets[1], 'name': secrets[2], 'restartCount': 9,
                                                            'state': {'waiting': {'reason': 'CrashLoopBackOff',
                                                                                  'message': ' '.join(secrets)}}}]}}]}
    hostile_counts = pod_restart_counts(hostile)  # the snapshot keys hold the names; a message must not
    total, worst = restart_deltas({k: 0 for k in hostile_counts}, hostile_counts)
    res = evaluate_light({'pods_rc': 0, 'pods': hostile, 'pod_restart_total': total, 'pod_restart_max': worst,
                          'disk_used_b': 999, 'disk_avail_b': 1, 'mem_avail_kb': 1,
                          'swap_total_kb': 10, 'swap_free_kb': 0, 'backup_mtime': NOW, 'backup_ok': False,
                          'bridge_enabled': True, 'bridge_ok': False,
                          'sync_enabled': True, 'sync_errors': 3, 'sync_age_s': 9, 'sync_window_min': 30}, NOW, th)
    res.update(evaluate_layers('full', {'wire': 1, 'calls': 1}))
    res.update(evaluate_layers('e2e', {'persistence': 1}))
    trans = [{'group': 'FAIL', 'key': k, 'body': r.body} for k, r in res.items() if not r.ok]
    title, prio, tags, body = compose(trans)
    shorts = ' '.join(r.short for r in res.values())  # the short texts go to logs/monitor.log
    case('privacy-no-internal-detail-in-message', len(trans) == len(res) == 10 and (total, worst) == (9, 9)
         and all(k in title for k in ('backup', 'bridge', 'pods', 'sync'))
         and not any(x in title + body + shorts for x in secrets), (title, body))
    case('privacy-invalid-key-with-internals-rejected',
         _raises(lambda: step({}, {'layer:' + secrets[3]: Result(False, 'x', 'x')}, NOW, Stub())))

    # --- full run through the real files
    d = tf.mkdtemp(prefix='monitor-selftest-')
    try:
        m = os.path.join(d, 'measure-light.json')
        with open(m, 'w') as f:
            json.dump(dict(disk(500), mem_avail_kb=2 * 1024 * 1024, swap_total_kb=0, swap_free_kb=0, backup_mtime=NOW,
                           pods_rc=0), f)
        with open(os.path.join(d, 'pods.json'), 'w') as f:
            json.dump(ok_pods, f)
        snd = Stub()
        run('light', m, NOW, d, snd, th)
        lines = open(os.path.join(d, 'status')).read().splitlines()
        state = json.load(open(os.path.join(d, 'state.json')))
        case('run-writes-state-and-sorted-status', not snd.sent and lines[0] == 'last_run=%d mode=light' % NOW
             and [l.split()[0] for l in lines[1:]] == ['key=backup', 'key=bridge', 'key=disk', 'key=mem', 'key=pods',
                                                       'key=swap', 'key=sync']
             and state['disk']['status'] == 'PASS', lines)

        # restart storm through the real files: baseline, quiet growth, storm, failed delivery, recovery
        snap = os.path.join(d, 'pod-restarts.json')

        def light(t, sender, *restarts):
            with open(os.path.join(d, 'pods.json'), 'w') as f:
                json.dump({'items': [pod(name='p%d' % i, restarts=n) for i, n in enumerate(restarts)]}, f)
            return run('light', m, t, d, sender, th)

        os.unlink(snap)
        snd = Stub()
        light(NOW + 900, snd, 100, 40)
        case('restart-first-run-records-baseline-without-alert', not snd.sent
             and json.load(open(snap)) == {'default/p0/c': 100, 'default/p1/c': 40}, snd.sent)
        light(NOW + 1800, snd, 102, 41)
        case('restart-small-growth-is-silent', not snd.sent and json.load(open(snap))['default/p0/c'] == 102, snd.sent)
        bad = Stub(ok=False)
        log = light(NOW + 2700, bad, 105, 41)
        case('restart-storm-undelivered-keeps-baseline', len(bad.sent) == 1 and json.load(open(snap))['default/p0/c'] == 102
             and any('ALERT-DELIVERY-FAILED FAIL pods' in l for l in log), log)
        log = light(NOW + 3600, snd, 105, 41)
        case('restart-storm-alerts-once-delivered', len(snd.sent) == 1 and snd.sent[0][0] == 'wire-monitor: FAIL pods'
             and '3 new container restarts' in snd.sent[0][3] and json.load(open(snap))['default/p0/c'] == 105, snd.sent)
        light(NOW + 4500, snd, 105, 41)
        case('restart-storm-recovers-when-counts-settle', len(snd.sent) == 2 and snd.sent[1][0] == 'wire-monitor: RECOVERED pods',
             snd.sent)
        with open(m, 'w') as f:  # kubectl gave no answer: the baseline must survive the outage
            json.dump(dict(disk(500), mem_avail_kb=2 * 1024 * 1024, swap_total_kb=0, swap_free_kb=0, backup_mtime=NOW,
                           pods_rc=1), f)
        light(NOW + 5400, Stub(), 999, 999)
        case('restart-baseline-kept-while-kubectl-fails', json.load(open(snap)) == {'default/p0/c': 105, 'default/p1/c': 41})
        state = json.load(open(os.path.join(d, 'state.json')))
        case('state-file-holds-only-status-entries', all(set(v) == {'status', 'since', 'last_alert'} for v in state.values())
             and all(KEY_RE.match(k) for k in state), sorted(state))
    finally:
        shutil.rmtree(d, ignore_errors=True)

    failed = sum(1 for _, ok in cases if not ok)
    print('selftest: %d passed, %d failed' % (len(cases) - failed, failed))
    return 1 if failed else 0


def _raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
