#!/usr/bin/env python3
# cli.py — interactive front for the tiktok harness. Asks for the settings, explains every
# case, lets you pick which ones to run, drives run.sh, and shows a result table.
#
#   ./cli.py            interactive
#   ./cli.py --last     rerun with the settings and case selection saved from the previous session
#   ./cli.py --matrix   print the coverage matrix and exit (tiktok coverage)
#   ./cli.py --plan     regenerate TEST_PLAN.md and exit
#
# Menus, the matrix and TEST_PLAN.md are all derived from cases.py: there is no list of tests
# here. Settings are remembered in .local/cli-settings.json. run.sh stays the single engine.
import atexit
import datetime
import hashlib
import json
import glob
import os
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse

from tiktok import cases, guardrails
from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
LOCAL = os.path.join(HERE, '.local')
SETTINGS_FILE = os.path.join(LOCAL, 'cli-settings.json')
RESULT_FILE = os.path.join(LOCAL, 'last-run.json')
PLAN_FILE = os.path.join(HERE, 'TEST_PLAN.md')
STATE_FILE = os.path.join(LOCAL, 'servers.json')   # servers run.sh left running for us to clean up

JSON = False        # --json: one {ok, result, warnings, notes, guardrails} object on stdout, the prose stays on stderr
WARNINGS = []
COMMAND_LINE = ''   # `tiktok …` as typed: the state-triggered notes of the --json answer are the ones for it


def warn(text):
    WARNINGS.append(text)
    say(f'{YELLOW}{text}{RESET}')


def emit(result, ok=True):
    """The --json answer of a command; its exit code."""
    from tiktok import notes
    triggered = [notes.compact(n) for n in notes.applicable(COMMAND_LINE, when_only=True)] if COMMAND_LINE else []
    text = json.dumps({'ok': ok, 'result': result, 'warnings': WARNINGS, 'notes': triggered,
                       'guardrails': guardrails.TEXT}, indent=1, ensure_ascii=False, default=str)
    print(guardrails.redact(text, guardrails.key_values(os.path.join(LOCAL, 'delivery-bundles'))))
    return 0 if ok else 1

BOLD, DIM, BLUE, GREEN, RED, YELLOW, RESET = '\033[1m', '\033[2m', '\033[1;34m', '\033[32m', '\033[31m', '\033[33m', '\033[0m'

PATHS = [
    ('/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8', '6ter HLS  (provisioned on staging; hashes to CloudFront from 127.0.0.1)'),
    ('/out/v1/6play/6play-6ter/cmaf_q2hyb21h/dash-short-hd.mpd', '6ter DASH'),
    ('/out/v1/6play/6play-w9/cmaf_q2hyb21h/hls-short-hd.m3u8', 'w9 HLS    (hashes to Fastly from 127.0.0.1)'),
]

DEFAULTS = {'client_ip': '127.0.0.1', 'path': PATHS[0][0], 'vcl': 'cached', 'falco': 'trace',
            'cf': 'snapshot', 'keep': False, 'overlay': '', 'tests': ['all']}

PLANNED_PREFIX = 'planned:'


# ---------------------------------------------------------------- prompt helpers
def say(text=''):
    print(text, file=sys.stderr)


def ask(prompt, default=''):
    try:
        raw = input(f'{prompt}{DIM} [{default}]{RESET}: ' if default else f'{prompt}: ')
    except (EOFError, KeyboardInterrupt):
        say('\nbye'); sys.exit(130)
    return raw.strip() or default


def choose(title, options, default=1):
    """options: list of (label, help). Returns the 1-based index chosen."""
    say(f'\n{BOLD}{title}{RESET}')
    for i, (label, help_) in enumerate(options, 1):
        say(f'  {i}. {label}' + (f'  {DIM}{help_}{RESET}' if help_ else ''))
    while True:
        raw = ask('choice', str(default))
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw)
        say(f'{RED}enter a number between 1 and {len(options)}{RESET}')


def yes_no(prompt, default=False):
    raw = ask(prompt + (' (Y/n)' if default else ' (y/N)'), 'y' if default else 'n').lower()
    return raw.startswith('y')


# ---------------------------------------------------------------- the case catalogue
def selector(entry):
    """How a selection refers to this entry: the method name, or a planned: slug."""
    if entry.test:
        return entry.method
    return PLANNED_PREFIX + entry.title.replace(' ', '')


def show_shape(cat):
    say(f'\n{cases.DIAGRAM}\n')
    for validator, letter, entries, counts in cat:
        if not entries:
            continue
        say(f"  {BOLD}{letter}){RESET} {validator['brief']:<23}"
            f"{DIM}{validator['cuts']:<22}({cases.counts_line(counts)}){RESET}")


def pick_tests(cat, previous):
    say(f'\n{BOLD}Cases{RESET}  {DIM}(number = one case, group letter = whole group, "all", ranges like 3-5, comma-separated){RESET}')
    say(f'{DIM}Group a walks the whole pipeline in one go and answers "does the pipeline work". The step'
        f'\ngroups answer "which link broke": they prove one validator each, sharing the real SID from a'
        f'\nlive Stream Router redirect for the happy case. Where a fault cannot come out of the real'
        f'\nminter (a bad signature, an expired SID) the token is forged at that validator instead.{RESET}')
    show_shape(cat)
    index, seen = {}, set()
    n = 0
    for validator, letter, entries, counts in cat:
        if not entries:
            continue
        say(f"\n {BOLD}{letter}) {validator['label']}{RESET}  {DIM}{validator['about']}{RESET}")
        for entry in entries:
            if not entry.primary:
                continue
            n += 1
            index[n] = selector(entry)
            seen.add(index[n])
            mark = {cases.COVERED: GREEN + '✓' + RESET, cases.FINDING: YELLOW + '!' + RESET,
                    cases.PLANNED: DIM + '·' + RESET}[entry.status]
            tag = '' if entry.status == cases.COVERED else f' {DIM}({entry.status}){RESET}'
            say(f'   {n:2d}. {mark} {entry.title}{tag}  {DIM}[{entry.origin}]{RESET}')
            say(f'       {DIM}{entry.proves}{RESET}')
            also = [e for e in entries if e.test == entry.test and not e.primary]
            if also:
                say(f"       {DIM}also asserts, in the same run: "
                    f"{', '.join(e.title for e in also)}{RESET}")
    letters = [letter for _, letter, entries, _ in cat if entries]
    default = ','.join(previous) if previous and set(previous) <= seen | {'all'} else 'all'
    while True:
        raw = ask('\nrun', default).lower().replace(' ', '')
        if raw == 'all':
            return ['all']
        chosen, ok = [], True
        for part in raw.split(','):
            if part in letters:
                group = next(e for v, letter, e, _ in cat if letter == part)
                chosen += [selector(entry) for entry in group if entry.primary]
            elif '-' in part and all(x.isdigit() for x in part.split('-')):
                lo, hi = (int(x) for x in part.split('-'))
                chosen += [index[i] for i in range(lo, hi + 1) if i in index]
            elif part.isdigit() and int(part) in index:
                chosen.append(index[int(part)])
            elif part in seen:
                chosen.append(part)
            else:
                ok = False
                say(f'{RED}unknown selection: {part}{RESET}')
        if ok and chosen:
            return list(dict.fromkeys(chosen))


def split_selection(s, entries):
    """(methods to run, planned entries to explain). "all" runs everything with a test."""
    if s['tests'] == ['all']:
        return ['all'], []
    wanted = set(s['tests'])
    methods = [e.method for e in entries if e.test and e.primary and e.method in wanted]
    planned = [e for e in entries if not e.test and selector(e) in wanted]
    return list(dict.fromkeys(methods)), planned


def explain_planned(planned):
    say(f'\n{BOLD}Recorded, not asserted{RESET}  {DIM}(declared in cases.py, nothing runs){RESET}')
    for entry in planned:
        say(f"\n  {DIM}{cases.MARKS[entry.status]}{RESET} {entry.title}  {DIM}[{entry.status}, {entry.origin}, "
            f"{cases.BY_KEY[entry.validator]['short']}]{RESET}")
        say(f'      would prove: {entry.proves}')
        if entry.note:
            say(f'      {DIM}{entry.note}{RESET}')


# ---------------------------------------------------------------- non-interactive selection
def resolve_selectors(entries, words):
    """Turn command-line words into method names to run.

    A word is a group letter (a-d), a validator short name (sr, fastly, cf, chain), "all", or any
    substring of a case's method name, title or proves line. Unknown words are an error rather
    than an empty run.
    """
    runnable = [e for e in entries if e.test and e.primary]
    letters = {letter: validator['key'] for validator, letter, group, _ in cases.groups(entries) if group}
    methods, unknown = [], []
    for word in words:
        word = word.lower()
        if word == 'all':
            return ['all'], []
        if word in letters:
            hits = [e.method for e in runnable if e.validator == letters[word]]
        elif word in {v['short'] for v in cases.VALIDATORS}:
            key = next(v['key'] for v in cases.VALIDATORS if v['short'] == word)
            hits = [e.method for e in runnable if e.validator == key]
        else:
            hits = [e.method for e in runnable
                    if word in e.method.lower() or word in e.title.lower() or word in e.proves.lower()]
        if not hits:
            unknown.append(word)
        methods += hits
    return list(dict.fromkeys(methods)), unknown


FLAGS = """  --proxy / --trace     fetch the real origins, or stay offline (overrides the saved mode)
  --keep                leave the servers running afterwards
  --path PATH           manifest path under test
  --client-ip IP        client address the token is minted for
  --overlay DIR         config-store overlay (a fixtures/configs.* directory)
  --skip-fastly         do not start falco
  --skip-cf             do not start cf-simulate
  --refresh-vcl         re-fetch the active VCL first
  --refresh-cf          re-fetch the CloudFront snapshot first
  --cf-function FILE    run a local build of the CloudFront function instead of the published one
  --kvs-set K=V         override one CloudFront store entry (repeatable)
  --snippet NAME=FILE   swap a cdn-video VCL snippet template into the Fastly VCL (repeatable);
                        NAME:TYPE:PRIO=FILE adds it, or moves it, to vcl_TYPE at priority PRIO
  --table D.K=V         set one Fastly dictionary item, declaring the dictionary if needed (repeatable)
  --vod-candidate DIR   replay the VoD edge changes of a cdn-video checkout DIR on the VoD bundle
                        (VoD Fastly snippets, edge function and policies on the VoD CloudFront edge)
  --build               force a wasm rebuild
  (--cf-function, --kvs-set, --snippet, --table and --vod-candidate apply to this invocation only
  and are never saved)"""


def apply_overrides(s, args):
    """Read the run flags off the command line into the settings. Returns the remaining words."""
    rest, i = [], 0
    while i < len(args):
        arg = args[i]
        take = lambda: args[i + 1] if i + 1 < len(args) else sys.exit(f'{arg} needs a value')
        if arg == '--proxy':
            s['falco'] = 'proxy'
        elif arg == '--trace':
            s['falco'] = 'trace'
        elif arg == '--keep':
            s['keep'] = True
        elif arg == '--path':
            s['path'] = take(); i += 1
        elif arg == '--client-ip':
            s['client_ip'] = take(); i += 1
        elif arg == '--overlay':
            s['overlay'] = take(); i += 1
        elif arg == '--skip-fastly':
            s['vcl'] = 'skip'
        elif arg == '--skip-cf':
            s['cf'] = 'skip'
        elif arg == '--refresh-vcl':
            s['vcl'] = 'refresh'
        elif arg == '--refresh-cf':
            s['cf'] = 'refresh'
        elif arg == '--build':
            s['build'] = True
        elif arg == '--cf-function':
            s['cf_function'] = os.path.abspath(take()); i += 1
        elif arg == '--kvs-set':
            s.setdefault('kvs_set', []).append(take()); i += 1
        elif arg == '--snippet':
            name, _, path = take().partition('=')
            s.setdefault('vcl_snippets', []).append(f'{name}={os.path.abspath(path)}'); i += 1
        elif arg == '--table':
            s.setdefault('vcl_tables', []).append(take()); i += 1
        elif arg == '--vod-candidate':
            s['vod_candidate'] = os.path.abspath(take()); i += 1
        elif arg.startswith('-'):
            sys.exit(f'unknown option: {arg}')
        else:
            rest.append(arg)
        i += 1
    return rest


# ---------------------------------------------------------------- settings
def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        return dict(DEFAULTS)


# Per-invocation overrides: a saved store override or local function would silently change every
# later `tiktok last` into a run against something that is not staging.
TRANSIENT = ('cf_function', 'kvs_set', 'vcl_snippets', 'vcl_tables', 'vod_candidate')


def save_settings(s):
    os.makedirs(LOCAL, exist_ok=True)
    with open(SETTINGS_FILE, 'w') as f:
        json.dump({k: v for k, v in s.items() if k not in TRANSIENT}, f, indent=2)


def prompt_settings(s):
    say(f'{BLUE}tiktok{RESET} — local harness: BFF srtoken -> Stream Router -> SID -> Fastly VCL / CloudFront Function')

    c = choose('Client address (the srtoken is minted for it, the SID carries it)', [
        ('127.0.0.1', 'no privilege needed; geolocation fixture covers it'),
        ('emulate a public IP with a loopback alias', 'sudo ifconfig lo0 alias <ip>; Stream Router binds on it; alias removed at the end unless servers are kept'),
    ], 1 if s['client_ip'].startswith('127.') else 2)
    s['client_ip'] = '127.0.0.1' if c == 1 else ask('public IP to emulate', s['client_ip'] if not s['client_ip'].startswith('127.') else '195.88.195.1')

    opts = [(p, h) for p, h in PATHS] + [('custom path', '')]
    cur = next((i for i, (p, _) in enumerate(PATHS, 1) if p == s['path']), len(opts))
    c = choose('Manifest path under test (the token is bound to it through r_hash)', opts, cur)
    s['path'] = PATHS[c - 1][0] if c <= len(PATHS) else ask('path', s['path'])

    c = choose('Fastly edge check (falco on the generated m6web VCL)', [
        ('use the cached VCL', 'fetched once into .local/, re-used afterwards'),
        ('refresh the VCL from Fastly first', 'fastly service vcl describe on the active version; needs an authenticated fastly CLI'),
        ('skip the Fastly checks', 'falco not started'),
    ], {'cached': 1, 'refresh': 2, 'skip': 3}[s['vcl']])
    s['vcl'] = ['cached', 'refresh', 'skip'][c - 1]

    if s['vcl'] != 'skip':
        c = choose('falco mode', [
            ('trace', 'offline: falco executes the VCL and reports its decision, nothing is fetched'),
            ('proxy to the staging origin', 'accepted requests really fetch the manifest from middle-cf-m6web (network + real traffic)'),
        ], 1 if s['falco'] == 'trace' else 2)
        s['falco'] = 'trace' if c == 1 else 'proxy'

    cf_current = {'snapshot': 1, 'refresh': 2, 'skip': 3}.get(
        s['cf'] if isinstance(s['cf'], str) else ('snapshot' if s['cf'] else 'skip'), 1)
    c = choose('CloudFront edge check (cf-simulate on the published function)', [
        ('use the cached snapshot', 'fixtures/cloudfront: behaviors, function code and key-value stores'),
        ('refresh the snapshot from AWS first', 'get-distribution + get-function --stage LIVE + list-keys; needs saml2aws login'),
        ('skip the CloudFront checks', 'cf-simulate not started'),
    ], cf_current)
    s['cf'] = ['snapshot', 'refresh', 'skip'][c - 1]
    s['keep'] = yes_no('Keep Stream Router and falco running afterwards (for follow.sh and manual curls)?', s['keep'])

    c = choose('Config-store fixture', [
        ('base configs', 'fixtures/configs: staging pools, real edge hosts'),
        ('configs.token overlay', 'fixtures/configs.token: synthetic cdn-*.test.example.com hosts, every SID format'),
        ('other overlay directory', ''),
    ], {'': 1, 'configs.token': 2}.get(s['overlay'], 3))
    if c == 3:
        s['overlay'] = ask('overlay directory (relative to fixtures/)', s['overlay'] or 'configs.blacklist')
    else:
        s['overlay'] = ['', 'configs.token'][c - 1]
    return s


def reconcile(s, entries):
    """Selecting a validator's cases while that validator is disabled would only produce skips."""
    methods, _ = split_selection(s, entries)
    if methods == ['all']:
        return s
    wanted = {e.validator for e in entries if e.test and e.method in methods}
    for validator in cases.VALIDATORS:
        if validator['key'] not in wanted or not validator['enables']:
            continue
        key = validator['enables']
        if key == 'vcl' and s['vcl'] == 'skip':
            say(f'{YELLOW}Fastly cases selected: enabling the Fastly check with the cached VCL{RESET}'); s['vcl'] = 'cached'
        if key == 'cf' and s['cf'] == 'skip':
            say(f'{YELLOW}CloudFront case selected: enabling the check with the cached snapshot{RESET}')
            s['cf'] = 'snapshot'
    return s


def command(s, methods):
    cmd = [os.path.join(HERE, 'run.sh'), '--client-ip', s['client_ip'], '--path', s['path']]
    if s.get('build'):
        cmd.append('--build')
    if s['vcl'] == 'skip':
        cmd.append('--skip-fastly')
    elif s['vcl'] == 'refresh':
        cmd.append('--refresh-vcl')
    if s['vcl'] != 'skip' and s['falco'] == 'proxy':
        cmd.append('--proxy-origin')
    if s['cf'] == 'skip':
        cmd.append('--skip-cf')
    elif s['cf'] == 'refresh':
        cmd.append('--refresh-cf')
    if s['keep']:
        cmd.append('--keep-running')
    if s['overlay']:
        cmd += ['--overlay', s['overlay']]
    if s.get('cf_function'):
        cmd += ['--cf-function', s['cf_function']]
    for entry in s.get('vcl_snippets', []):
        cmd += ['--vcl-snippet', entry]
    for entry in s.get('vcl_tables', []):
        cmd += ['--vcl-table', entry]
    if s.get('vod_candidate'):
        cmd += ['--vod-candidate', s['vod_candidate']]
    for entry in s.get('kvs_set', []):
        cmd += ['--kvs-set', entry]
    if methods != ['all']:
        for method in methods:
            cmd += ['-k', method]
    return cmd


# ---------------------------------------------------------------- resource cleanup
# What each harness server listens on, and how to recognise it in the process table, so servers
# that outlived their state file can still be found and stopped.
PORTS = [('stream-router', int(os.environ.get('SR_PORT', '7676')), ('viceroy', 'compute serve')),
         ('falco', int(os.environ.get('FALCO_PORT', '3124')), ('falco',)),
         ('falco', int(os.environ.get('FALCO_OFF_PORT', '3126')), ('falco',)),
         ('falco', int(os.environ.get('FALCO_GEO_PORT', '3127')), ('falco',)),
         ('falco', int(os.environ.get('FALCO_GEO_IN_PORT', '3128')), ('falco',)),
         ('cf-simulate', int(os.environ.get('CF_PORT', '3125')), ('cf-simulate.js',)),
         ('cf-simulate', int(os.environ.get('VOD_CF_PORT', '3135')), ('cf-simulate.js',)),
         ('falco', int(os.environ.get('VOD_FALCO_PORT', '3136')), ('falco',)),
         ('falco', int(os.environ.get('VOD_FALCO_GEO_PORT', '3137')), ('falco',))]


def port_orphans():
    """[(name, pid, port)] harness servers listening that no state file accounts for."""
    found = []
    for name, port, markers in PORTS:
        try:
            pids = subprocess.run(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-t'],
                                  capture_output=True, text=True, timeout=10).stdout.split()
        except (OSError, subprocess.SubprocessError):
            return found
        for pid in pids:
            command = subprocess.run(['ps', '-o', 'command=', '-p', pid],
                                     capture_output=True, text=True).stdout
            if any(marker in command for marker in markers):
                found.append((name, int(pid), port))
    return found


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def leftovers():
    """Servers a --keep-running run left behind, as recorded by run.sh."""
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    st['running'] = [(name, pid) for name, pid in
                     (('stream-router', st.get('sr_pid')), ('falco', st.get('falco_pid')),
                      ('falco (validation off)', st.get('falco_off_pid')),
                      ('falco (geo-blocking)', st.get('falco_geo_pid')),
                      ('falco (geo-allowed)', st.get('falco_geo_in_pid')), ('cf-simulate', st.get('cf_pid')),
                      ('cf-simulate (VoD)', st.get('vod_cf_pid')), ('falco (VoD)', st.get('vod_falco_pid')),
                      ('falco (VoD geo-blocking)', st.get('vod_falco_geo_pid')))
                     if pid and alive(pid)]
    return st


def terminate(name, pid, note=''):
    if not alive(pid):
        return True          # already gone: stopping its child often takes the parent with it
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as err:
        say(f'{YELLOW}could not stop {name} (pid {pid}): {err}{RESET}')
        return False
    for _ in range(50):              # give it 5s to go down on its own (it takes its child too)
        if not alive(pid):
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    say(f'{DIM}stopped {name} (pid {pid}){note}{RESET}')
    return True


def stop_servers(quiet=False):
    """Stop anything a kept-alive run left running and drop its loopback alias.

    Also sweeps servers still holding the harness ports with no state file behind them, which is
    what a run that died on a port conflict used to leave.
    """
    st = leftovers()
    known = {pid for _, pid in (st['running'] if st else [])}
    for name, pid, port in port_orphans():
        if pid not in known:
            terminate(name, pid, f' on port {port}, left without a state file')
    if not st:
        return
    for name, pid in st['running']:
        terminate(name, pid)
    if st.get('alias') in (1, '1', True) and not str(st.get('client_ip', '')).startswith('127.'):
        ip = st['client_ip']
        say(f'{DIM}removing loopback alias {ip} (sudo){RESET}')
        if subprocess.call(['sudo', 'ifconfig', 'lo0', '-alias', ip]) != 0:
            say(f'{YELLOW}alias {ip} still up; remove it with: sudo ifconfig lo0 -alias {ip}{RESET}')
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    if not st['running'] and not quiet:
        say(f'{DIM}nothing left running{RESET}')


def adopt_leftovers():
    """A previous session may have left servers up; offer to reuse or stop them."""
    st = leftovers()
    if not st or not st['running']:
        if st:
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
        return
    names = ', '.join(f'{n} (pid {p})' for n, p in st['running'])
    say(f'{YELLOW}a previous session left running: {names}{RESET}')
    if yes_no('stop them now?', True):
        stop_servers()
    else:
        say(f'{DIM}left as is; the next run will fail if it needs the same ports{RESET}')


# ---------------------------------------------------------------- run + report
def run(s, entries):
    methods, planned = split_selection(s, entries)
    if planned:
        explain_planned(planned)
    if not methods:
        say(f'\n{DIM}nothing to run: every selected case is planned only{RESET}')
        return 0
    # A --keep run leaves its servers up for follow.sh and manual curls; the next run needs the
    # ports back. Starting one supersedes them, so take them down rather than failing on the port.
    held = [name for name, _ in (leftovers() or {}).get('running', [])] or \
           [name for name, _, _ in port_orphans()]
    if held:
        say(f"{DIM}reclaiming the ports from the previous run ({', '.join(held)}){RESET}")
        stop_servers(quiet=True)
    cmd = command(s, methods)
    say(f'\n{DIM}$ {" ".join(cmd)}{RESET}\n')
    try:
        os.remove(RESULT_FILE)
    except OSError:
        pass
    rc = subprocess.call(cmd, cwd=HERE)
    report()
    return rc


def fingerprint(res):
    """The environment axis, held constant for a whole run: a green table means little without it."""
    st = res.get('settings') or {}
    shown = [('client', st.get('client_ip', res.get('client_ip'))),
             ('path', st.get('path', res.get('path'))),
             ('channel', st.get('channel')),
             ('falco', st.get('falco') or ('proxy' if res.get('proxy') else 'trace' if res.get('falco_url') else 'off')),
             ('vcl', st.get('vcl')),
             ('overlay', st.get('overlay') or 'base'),
             ('cloudfront', st.get('cf')),
             ('cf-function', st.get('cf_function') or None),
             ('kvs-set', st.get('cf_kvs') or None),
             ('snippet', st.get('vcl_changes') or None),
             ('minter', st.get('minter'))]
    return '  '.join(f'{k}={v}' for k, v in shown if v is not None)


def report():
    try:
        with open(RESULT_FILE) as f:
            res = json.load(f)
    except (OSError, ValueError):
        say(f'{YELLOW}no result file written (the run stopped before the tests){RESET}'); return
    icon = {'pass': f'{GREEN}PASS{RESET}', 'fail': f'{RED}FAIL{RESET}', 'error': f'{RED}ERR {RESET}', 'skip': f'{DIM}skip{RESET}'}
    say(f'\n{BOLD}Results{RESET}  {fingerprint(res)}')
    for validator in cases.VALIDATORS:
        rows = [t for t in res['tests'] if t.get('validator') == validator['key']]
        if not rows:
            continue
        say(f"\n {validator['label']}")
        for t in rows:
            title = (f"{t.get('token', '')} {t.get('fault', '')}".strip() or t['name'])
            if t.get('variant'):
                title += f" ({t['variant']})"
            title = title[:36]
            finding = f"{YELLOW} (finding){RESET}" if t.get('case_status') == cases.FINDING else ''
            say(f"   {icon[t['status']]}  {title:<36} {DIM}[{t.get('origin', '')}]{RESET}{finding}"
                f"  {DIM}{t['duration_ms']} ms{RESET}")
            if t['status'] in ('fail', 'error'):
                say(f"         {RED}{t['message'].splitlines()[0][:160]}{RESET}")
            elif t['status'] == 'skip':
                say(f"         {DIM}{t['message']}{RESET}")
    unknown = [t for t in res['tests'] if not t.get('validator')]
    for t in unknown:
        say(f"   {icon[t['status']]}  {t['name']} {YELLOW}(no @case declaration){RESET}")
    counts = {k: sum(1 for t in res['tests'] if t['status'] == k) for k in ('pass', 'fail', 'error', 'skip')}
    findings = sum(1 for t in res['tests'] if t.get('case_status') == cases.FINDING and t['status'] == 'pass')
    say(f'\n {GREEN}{counts["pass"]} passed{RESET}, {RED}{counts["fail"] + counts["error"]} failed{RESET}, '
        f'{counts["skip"]} skipped'
        + (f', {YELLOW}{findings} finding{"s" if findings > 1 else ""} still true{RESET}'
           if findings else '')
        + f'   {DIM}logs: {LOCAL}/stream-router.log, falco.log{RESET}')


def follow(s):
    env = dict(os.environ, CLIENT_IP=s['client_ip'])
    args = [os.path.join(HERE, 'follow.sh')]
    if s['vcl'] == 'skip' or s['falco'] != 'proxy':
        if yes_no('falco is not proxying: send the SID URL to the real staging edge instead?', True):
            args.append('--real')
        else:
            say(f'{YELLOW}in trace mode the edge hop returns the falco JSON report, not a manifest{RESET}')
    if yes_no('random edge pick (random_seed=true)?', False):
        args.append('--random-seed')
    args.append(ask('path', s['path']))
    subprocess.call(args, cwd=HERE, env=env)


def write_plan(entries):
    with open(PLAN_FILE, 'w') as f:
        f.write(cases.render_plan(entries))
    say(f'{DIM}wrote {PLAN_FILE}{RESET}')


# ---------------------------------------------------------------- commands
def _settings_and_words(args):
    s = load_settings()
    words = apply_overrides(s, args)
    return s, words


def cmd_run(args, entries):
    s, words = _settings_and_words(args)
    if not words:
        return interactive(s, entries)
    methods, unknown = resolve_selectors(entries, words)
    if unknown:
        say(f"{RED}nothing matches: {', '.join(unknown)}{RESET}")
        say(f'{DIM}try a group letter (a-d), a validator (sr, fastly, cf, chain), "all", '
            f'or part of a case name — `tiktok cases` lists them{RESET}')
        return 2
    s['tests'] = methods
    s = reconcile(s, entries)
    save_settings(s)
    say(f'{DIM}{len(methods)} case(s): {", ".join(methods)}{RESET}' if methods != ['all'] else '')
    return run(s, entries)


def cmd_last(args, entries):
    s, _ = _settings_and_words(args)
    return run(reconcile(s, entries), entries)


def cmd_all(args, entries):
    s, _ = _settings_and_words(args)
    s['tests'] = ['all']
    save_settings(s)
    return run(s, entries)


def cmd_coverage(args, entries):
    print(cases.render_matrix(entries))
    return 0


def cmd_cases(args, entries):
    """The declared cases, filtered by the words given."""
    shown = 0
    for validator, letter, group, counts in cases.groups(entries):
        rows = [e for e in group if e.primary and
                (not args or any(w.lower() in f'{e.method} {e.title} {e.proves}'.lower() for w in args))]
        if not rows:
            continue
        say(f"\n {BOLD}{letter}) {validator['label']}{RESET}  {DIM}{cases.counts_line(counts)}{RESET}")
        for entry in rows:
            mark = {cases.COVERED: GREEN + '✓' + RESET, cases.FINDING: YELLOW + '!' + RESET,
                    cases.PLANNED: DIM + '·' + RESET}[entry.status]
            name = entry.method or f'{DIM}(no test){RESET}'
            say(f'   {mark} {name:<34} {DIM}{entry.title} [{entry.origin}]{RESET}')
            say(f'       {DIM}{entry.proves}{RESET}')
            shown += 1
    say(f'\n {shown} case(s){"" if not args else " matching " + " ".join(args)}')
    return 0


def cmd_plan(args, entries):
    write_plan(entries)
    return 0


def cmd_check(args, entries):
    if any(a.startswith('--plan=') for a in args):
        return check_plan(args)
    problems = cases.check()
    for problem in problems:
        say(f'{RED}{problem}{RESET}')
    say(f'{len(entries)} entries, {len(problems)} problem(s)')
    return 1 if problems else 0


def cmd_settings(args, entries):
    s = reconcile(prompt_settings(load_settings()), entries)
    save_settings(s)
    say(f'\n{DIM}saved to {SETTINGS_FILE}{RESET}')
    return 0


def cmd_follow(args, entries):
    s, words = _settings_and_words(args)
    if words:
        s['path'] = words[0]
    follow(s)
    return 0


def cmd_refresh(args, entries):
    """Re-fetch both edge artifacts without running anything."""
    s, _ = _settings_and_words(args)
    cmd = [os.path.join(HERE, 'run.sh'), '--refresh-only', '--refresh-vcl', '--refresh-cf']
    if s['overlay']:
        cmd += ['--overlay', s['overlay']]
    return subprocess.call(cmd, cwd=HERE)


STAGING_SR_HOST = os.environ.get('SR_STAGING_HOST', 'sr-m6web.live.staging.6cloud.fr')


def egress_ip():
    """The address a remote Stream Router will see us come from.

    Not the same thing as the harness's client address: --client-ip is emulated with a loopback
    alias, which exists only on this machine. A token minted for it is refused by staging, with
    the same token:bff-jwt:invalid a genuinely foreign token would get.
    """
    try:
        done = subprocess.run(['dig', '+short', 'myip.opendns.com', '@resolver1.opendns.com'],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ''
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else ''


def cmd_token(args, entries):
    """Mint one srtoken by hand, for the address the target will actually see."""
    s = load_settings()
    local = '--local' in args
    quiet = '--token-only' in args
    check = '--check' in args
    rest = [a for a in args if a not in ('--local', '--token-only', '--check')]
    ip, ttl, path = None, None, None
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ('--ip', '--ttl', '--path'):
            if i + 1 >= len(rest):
                say(f'{RED}{arg} needs a value{RESET}'); return 2
            value = rest[i + 1]
            ip, ttl, path = (value, ttl, path) if arg == '--ip' else \
                            (ip, int(value), path) if arg == '--ttl' else (ip, ttl, value)
            i += 2
            continue
        if arg.startswith('-'):
            say(f'{RED}unknown option: {arg}{RESET}'); return 2
        path = arg
        i += 1

    path = path or s['path']
    if local:
        ip = ip or s['client_ip']
        base = f"http://{s['client_ip']}:{os.environ.get('SR_PORT', '7676')}"
    else:
        ip = ip or egress_ip()
        if not ip:
            say(f'{RED}could not determine this machine\'s public address{RESET}')
            say(f'{DIM}pass it with --ip, or use --local for the harness\'s own server{RESET}')
            return 2
        base = f'https://{STAGING_SR_HOST}'

    from tiktok import e2e_test                      # the same minter the suite uses, with the same defaults
    token, claims = e2e_test.mint_srtoken(path=path, ip=ip, **({'ttl': ttl} if ttl else {}))
    print(token)
    if quiet:
        return 0

    url = f'{base}{path}?srtoken={token}'
    minter = ("the BFF's own builder" if e2e_test.MINTER == 'php'
              else 'the stdlib fallback (install the real one with: make e2e-minter)')
    say(f'\n{DIM}minted by {minter}{RESET}')
    say(f'  geo.ip   {ip}' + (f'  {DIM}(this machine, as {STAGING_SR_HOST} sees it){RESET}'
                              if not local else f'  {DIM}(the harness\'s loopback alias){RESET}'))
    say(f'  r_hash   sha1({path})')
    say(f"  expires  in {ttl or 28800}s")
    say(f'\n{BOLD}curl{RESET} \'{url}\'')
    if not check:
        say(f'{DIM}add --check to send it now{RESET}')
        return 0

    say('')
    done = subprocess.run(['curl', '-s', '-D-', '-o', '/dev/null', '--max-time', '25', url],
                          capture_output=True, text=True)
    status, decision, location = '', '', ''
    for line in done.stdout.splitlines():
        line = line.strip()
        if line.upper().startswith('HTTP'):
            status = line
        elif line.lower().startswith('x-streamrouter-decision:'):
            decision = line.split(':', 1)[1].strip()
        elif line.lower().startswith('location:'):
            location = line.split(':', 1)[1].strip()
    verdict = GREEN if status.split(' ')[-1].startswith('3') else RED
    say(f'  {verdict}{status or "no response"}{RESET}  {decision}')
    if location:
        say(f'  {DIM}-> {location[:120]}{"..." if len(location) > 120 else ""}{RESET}')
    return 0 if decision.startswith('Redirect') else 1


def cmd_sid(args, entries):
    """Exchange an srtoken for the SID Stream Router issues for it."""
    s = load_settings()
    local = '--local' in args
    quiet = '--token-only' in args
    check = '--check' in args
    rest = [a for a in args if a not in ('--local', '--token-only', '--check')]
    path, srtoken = None, None
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == '--path':
            if i + 1 >= len(rest):
                say(f'{RED}--path needs a value{RESET}'); return 2
            path, i = rest[i + 1], i + 2
            continue
        if arg.startswith('-'):
            say(f'{RED}unknown option: {arg}{RESET}'); return 2
        srtoken = arg
        i += 1

    if srtoken is None and not sys.stdin.isatty():      # `tiktok token --token-only | tiktok sid`
        srtoken = sys.stdin.read().strip() or None

    from tiktok import e2e_test
    path = path or s['path']
    if local:
        base = f"http://{s['client_ip']}:{os.environ.get('SR_PORT', '7676')}"
        ip = s['client_ip']
    else:
        base = f'https://{STAGING_SR_HOST}'
        ip = egress_ip()

    if srtoken is None:
        if not ip:
            say(f'{RED}no srtoken given and this machine\'s public address is unknown{RESET}')
            return 2
        srtoken, _ = e2e_test.mint_srtoken(path=path, ip=ip)
        say(f'{DIM}no srtoken given, minted one for {ip}{RESET}')

    # r_hash binds the token to one path: catching a mismatch here beats reading a 498 later.
    try:
        _, claims, _ = e2e_test.jwt_parts(srtoken)
    except (ValueError, KeyError):
        say(f'{RED}that does not decode as a JWT{RESET}'); return 2
    expected = hashlib.sha1(path.encode()).hexdigest()
    if claims.get('r_hash') and claims['r_hash'] != expected:
        say(f'{YELLOW}this srtoken is bound to another path (r_hash mismatch){RESET}')
        say(f'{DIM}  pass the path it was minted for with --path, or Stream Router will '
            f'answer token:bff-jwt:invalid{RESET}')

    url = f'{base}{path}?srtoken={srtoken}'
    done = subprocess.run(['curl', '-s', '-D-', '-o', '/dev/null', '--max-time', '25', url],
                          capture_output=True, text=True)
    status, decision, location = '', '', ''
    for line in done.stdout.splitlines():
        line = line.strip()
        if line.upper().startswith('HTTP'):
            status = line
        elif line.lower().startswith('x-streamrouter-decision:'):
            decision = line.split(':', 1)[1].strip()
        elif line.lower().startswith('location:'):
            location = line.split(':', 1)[1].strip()

    if not location:
        say(f'{RED}{status or "no response"}{RESET}  {decision}')
        say(f'{DIM}Stream Router issued no SID; the decision reason says why{RESET}')
        return 1

    split = urllib.parse.urlsplit(location)
    sid = split.path[1:len(split.path) - len(path)]
    print(sid)
    if quiet:
        return 0

    _, sid_claims, _ = e2e_test.jwt_parts(sid)
    say(f'\n{DIM}{status}{RESET}  {decision}')
    say(f'  issued by  {split.hostname}')
    say('  claims     ' + '  '.join(f'{k}={sid_claims[k]}' for k in ('sub', 'ip', 'exp') if k in sid_claims))
    say(f"  scope      {sid_claims.get('scope', '-')}")
    say(f'\n{BOLD}curl{RESET} \'{location}\'')
    if not check:
        say(f'{DIM}add --check to follow it to the edge{RESET}')
        return 0

    edge = subprocess.run(['curl', '-s', '-D-', '-o', '/dev/null', '--max-time', '25', location],
                          capture_output=True, text=True)
    head = [l.strip() for l in edge.stdout.splitlines() if l.strip().upper().startswith('HTTP')
            or l.lower().startswith('content-type:')]
    served = head and head[0].split(' ')[-1].startswith('2')
    say(f"\n  {GREEN if served else RED}{'  '.join(head) or 'no response'}{RESET}")
    return 0 if served else 1


FALCO_INSTANCES = os.path.join(LOCAL, 'falco-instances.json')


def falco_instances():
    try:
        with open(FALCO_INSTANCES) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return {}
    return {port: meta for port, meta in saved.items() if alive(meta.get('pid'))}


def save_falco_instances(instances):
    os.makedirs(LOCAL, exist_ok=True)
    with open(FALCO_INSTANCES, 'w') as f:
        json.dump(instances, f, indent=2)


def cmd_falco(args, entries):
    """Run falco on a VCL file of your choosing, on a port of your choosing."""
    port, vcl, proxy, stop, changes = '3124', None, False, False, []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ('--port', '--snippet', '--table'):
            if i + 1 >= len(args):
                say(f'{RED}{arg} needs a value{RESET}'); return 2
            if arg == '--port':
                port = args[i + 1]
            elif arg == '--snippet':
                name, _, path = args[i + 1].partition('=')
                changes += ['--snippet', f'{name}={os.path.abspath(path)}']
            else:
                changes += ['--table', args[i + 1]]
            i += 2
            continue
        if arg == '--proxy':
            proxy = True
        elif arg == '--stop':
            stop = True
        elif arg.startswith('-'):
            say(f'{RED}unknown option: {arg}{RESET}'); return 2
        else:
            vcl = arg
        i += 1

    instances = falco_instances()
    if stop:
        targets = {port: instances[port]} if port in instances else ({} if '--port' in args else instances)
        if not targets:
            say(f'{DIM}no falco started by tiktok is running{RESET}')
            return 0
        for running_port, meta in list(targets.items()):   # targets may be `instances` itself
            terminate(f'falco on {running_port}', meta['pid'])
            instances.pop(running_port, None)
        save_falco_instances(instances)
        return 0

    if port in instances:
        say(f"{YELLOW}falco is already running on {port} (pid {instances[port]['pid']}, "
            f"{os.path.basename(instances[port]['vcl'])}){RESET}")
        say(f'{DIM}stop it with: tiktok falco --stop --port {port}{RESET}')
        return 2

    if vcl is None:                      # the candidate if you made one, else the fetched VCL
        candidate = os.path.join(LOCAL, 'candidate.vcl')
        vcl = candidate if os.path.exists(candidate) else os.path.join(LOCAL, 'm6web-generated.vcl')
    vcl = os.path.abspath(vcl)
    if not os.path.exists(vcl):
        say(f'{RED}no such VCL file: {vcl}{RESET}')
        say(f'{DIM}fetch the deployed one with: tiktok refresh{RESET}')
        return 2
    if changes:                          # the VCL a cdn-video change would deploy
        built = os.path.join(LOCAL, f'candidate-{port}.vcl')
        if subprocess.call([sys.executable, os.path.join(HERE, 'vcl-candidate.py'), vcl, built] + changes,
                           stdout=subprocess.DEVNULL) != 0:
            return 2
        vcl = built

    # falco simulate has no port flag; it reads .falco.yaml from its working directory.
    work = os.path.join(LOCAL, f'falco-{port}')
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, '.falco.yaml'), 'w') as f:
        f.write(f'simulator:\n  port: {port}\n')
    log = os.path.join(LOCAL, f'falco-{port}.log')
    command = ['falco', 'simulate'] + (['--proxy'] if proxy else []) + [vcl]
    with open(log, 'w') as out:
        process = subprocess.Popen(command, cwd=work, stdout=out, stderr=subprocess.STDOUT)

    for _ in range(100):                 # 10s for the simulator to bind
        if subprocess.run(['nc', '-z', '127.0.0.1', port], capture_output=True).returncode == 0:
            break
        if process.poll() is not None:
            say(f'{RED}falco exited immediately{RESET}')
            say(f'{DIM}{open(log).read().strip()[-400:]}{RESET}')
            return 1
        time.sleep(0.1)
    else:
        process.terminate()
        say(f'{RED}falco did not come up on {port}; see {log}{RESET}')
        return 1

    instances[port] = {'pid': process.pid, 'vcl': vcl, 'proxy': proxy}
    save_falco_instances(instances)
    say(f"{DIM}falco {'proxying to the real origins' if proxy else 'in trace mode'} on "
        f"http://127.0.0.1:{port}{RESET}")
    say(f'  vcl   {vcl}')
    say(f'  log   {log}')
    say(f"\n{BOLD}curl{RESET} -H 'Host: {os.environ.get('EDGE_HOST', 'edge-fastly-m6web.live.staging.6cloud.fr')}' "
        f"'http://127.0.0.1:{port}/<sid>{load_settings()['path']}'")
    say(f'{DIM}a SID to replay: tiktok sid --token-only  ·  stop it: tiktok falco --stop'
        f"{'' if port == '3124' else f' --port {port}'}{RESET}")
    return 0


TRACE_STATE = os.path.join(LOCAL, 'trace.json')
TRACE_LOG = os.path.join(LOCAL, 'trace.log')


def trace_instance():
    """{'pid', 'port'} of the debugger `tiktok trace --start` left running, or None."""
    try:
        with open(TRACE_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    return st if alive(st.get('pid')) else None


def boot_failure(port, wait=15):
    """The engines' boot error of the Tracer on port ('' when booted or still booting after wait seconds): the
    port checks come first, so a conflict shows within a second or two."""
    import urllib.request
    for _ in range(wait * 2):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/meta', timeout=5) as resp:
                meta = json.load(resp)
            if meta.get('failed') or meta.get('ready'):
                return meta.get('failed') or ''
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return ''


def stop_trace():
    st = trace_instance()
    if st:
        terminate(f"the request debugger on {st['port']}", st['pid'])
    try:
        os.remove(TRACE_STATE)
    except OSError:
        pass
    return bool(st)


def cmd_trace(args, entries):
    """The request debugger: runs the chain locally and lets you scrub through every stage."""
    if '--start' in args:
        from tiktok import autoconfig
        args = list(args)
        try:
            if '--profile' in args:
                pos = args.index('--profile')
                if pos + 1 == len(args) or '--delivery-profile' in args:
                    raise ValueError('Use --profile ID or --delivery-profile FILE, not both')
                path = autoconfig.selected_profile(args[pos + 1])
                args[pos:pos + 2] = ['--delivery-profile', path]
            elif '--delivery-profile' not in args:
                path = autoconfig.selected_profile()
                if path:
                    args += ['--delivery-profile', path]
            if '--delivery-profile' in args:
                pos = args.index('--delivery-profile')
                if pos + 1 == len(args):
                    raise ValueError('--delivery-profile requires a filename')
                args[pos + 1] = os.path.abspath(os.path.expanduser(args[pos + 1]))
        except (OSError, ValueError) as err:
            say(str(err))
            return 2
    server = [sys.executable, os.path.join(HERE, 'ui', 'server.py')]
    if '--stop' in args:
        if not stop_trace():
            say(f'{DIM}no request debugger is running{RESET}')
        return 0
    if '--start' not in args:
        say(f'{RED}tiktok trace needs --start or --stop{RESET}')
        return usage('trace') or 2
    args = [arg for arg in args if arg != '--start']
    if stop_trace():                     # --start restarts: a running one serves the code and bundle it started with
        say(f'{DIM}restarting the request debugger{RESET}')
    port = args[args.index('--port') + 1] if '--port' in args[:-1] else os.environ.get('UI_PORT', '7691')
    os.makedirs(LOCAL, exist_ok=True)
    with open(TRACE_LOG, 'w') as out:    # its own session: closing this terminal must not take it down
        process = subprocess.Popen(server + args, cwd=HERE, stdout=out, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(100):                 # 10s for the page to bind (the engines boot after that)
        if subprocess.run(['nc', '-z', '127.0.0.1', port], capture_output=True).returncode == 0:
            break
        if process.poll() is not None:
            say(f'{RED}the request debugger exited immediately{RESET}')
            say(f'{DIM}{open(TRACE_LOG).read().strip()[-400:]}{RESET}')
            return 1
        time.sleep(0.1)
    else:
        terminate('the request debugger', process.pid)
        say(f'{RED}the request debugger did not come up on {port}; see {TRACE_LOG}{RESET}')
        return 1
    with open(TRACE_STATE, 'w') as f:
        json.dump({'pid': process.pid, 'port': port}, f)
    failed = boot_failure(port)
    if failed:
        say(f'{RED}the request debugger cannot start its engines: {failed}{RESET}')
        stop_trace()
        return emit({'failed': failed}, ok=False) if JSON else 1
    say(f'{DIM}request debugger on http://127.0.0.1:{port} (engines starting; Stream Router takes a few seconds){RESET}')
    say(f'  log   {TRACE_LOG}')
    say(f'{DIM}stop it: tiktok trace --stop{RESET}')
    return emit({'url': f'http://127.0.0.1:{port}', 'pid': process.pid, 'log': TRACE_LOG}) if JSON else 0


def cmd_stop(args, entries):
    stopped = stop_trace()
    for running_port, meta in falco_instances().items():
        terminate(f'falco on {running_port}', meta['pid'])
    save_falco_instances({})
    st = leftovers()
    if not (st and st['running']) and not port_orphans():
        if not stopped:
            say(f'{DIM}nothing left running{RESET}')
        return 0
    stop_servers()
    return 0


COMMANDS = [
    ('run', cmd_run, 'run cases; with no selector, pick them interactively', [
        'tiktok run                     settings, case picker, results',
        'tiktok run cf                  every CloudFront case',
        'tiktok run expired             every case about expiry, at any validator',
        'tiktok run test_fastly_sid_valid --proxy',
    ]),
    ('last', cmd_last, 'repeat the previous selection and settings, no prompts', [
        'tiktok last',
    ]),
    ('all', cmd_all, 'run every case with the saved settings', [
        'tiktok all',
        'tiktok all --proxy --path /out/v1/6play/6play-w9/cmaf_q2hyb21h/hls-short-hd.m3u8',
    ]),
    ('cases', cmd_cases, 'list the declared cases, filtered by a word', [
        'tiktok cases',
        'tiktok cases rotation',
    ]),
    ('coverage', cmd_coverage, 'the coverage matrix of the cases: token x fault x validator, gaps included', [
        'tiktok coverage',
    ]),
    ('plan', cmd_plan, 'regenerate TEST_PLAN.md from the declarations', ['tiktok plan']),
    ('check', cmd_check, 'verify the declarations; with --plan, judge a terraform plan before it is deployed', [
        'tiktok check                             the declarations (naming, duplicates, forgeries)',
        'tiktok check --plan=PLAN.json[,…] [--profile=ID,…] [--family=…]',
        '                                         the matrix on the deployed bundles, then with the plans applied',
        '                                         (Fastly snippets and dictionaries, CloudFront function code), diffed:',
        '                                         "no new violation" or the list. Profiles: those the plans touch.',
        '                                         PLAN: `terraform show -json X.tfplan > PLAN.json`, or the .tfplan in',
        '                                         its layer (state key + workspace: cdn-video CLAUDE.md). Never apply.',
    ]),
    ('settings', cmd_settings, 'review and save the run settings without running', ['tiktok settings']),
    ('follow', cmd_follow, 'walk one request hop by hop up to the manifest', [
        'tiktok follow',
        'tiktok follow /out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8',
    ]),
    ('refresh', cmd_refresh, 're-fetch the VCL and the CloudFront snapshot, run nothing', [
        'tiktok refresh',
    ]),
    ('token', cmd_token, 'mint one srtoken by hand, for the address the target will see', [
        'tiktok token                   for this machine\'s public address, against staging',
        'tiktok token --check           mint it and send it, showing the decision',
        'tiktok token --local           for the harness\'s own client address and server',
        'tiktok token /out/v1/6play/6play-w9/cmaf_q2hyb21h/hls-short-hd.m3u8 --ttl -60',
        'T=$(tiktok token --token-only) use it in a script',
    ]),
    ('falco', cmd_falco, 'run falco on a VCL file and port of your choosing', [
        'tiktok falco                              the candidate VCL, or the fetched one, on 3124',
        'tiktok falco .local/candidate.vcl --port 3130',
        'tiktok falco /path/to/other.vcl --proxy   accepted requests reach the real origins',
        'tiktok falco --snippet jwt-recv=<cdn-video>/.cloud/terraform/60_fastly/vcl/jwt_recv.vcl',
        '             --table token_config.enabled=false --port 3130',
        '                                          the VCL a cdn-video change would deploy',
        'tiktok falco --stop [--port N]            stop one, or all of them',
    ]),
    ('sid', cmd_sid, 'exchange an srtoken for the SID Stream Router issues for it', [
        'tiktok token --token-only | tiktok sid   the pair, end to end',
        'tiktok sid                               mints an srtoken first, then exchanges it',
        'tiktok sid <srtoken> --check             follow the redirect to the edge as well',
        'tiktok sid --local                       against the harness\'s own Stream Router',
    ]),
    ('trace', cmd_trace, 'the request debugger: trace one request step by step in the browser', [
        'tiktok trace --start --open             start it in the background and open http://127.0.0.1:7691',
        'tiktok trace --start --port 7700        on another port',
        'tiktok trace --start --bind 0.0.0.0     reachable from the LAN (no auth: trusted networks only)',
        'tiktok trace --start --no-real          stub origin only, nothing leaves this machine',
        'tiktok trace --start --middle-overlay FILE   trace a CloudFront change not deployed yet',
        'tiktok trace --start --middle-origin real    the simulated middle fetches the real origins',
        'tiktok trace --start --vod-candidate DIR     a cdn-video checkout\'s VoD changes on a VoD profile',
        'tiktok trace --stop                     stop it',
    ]),
    ('stop', cmd_stop, 'stop servers a kept-alive run or tiktok trace left behind', ['tiktok stop']),
]
def cmd_autoconfig(args, entries):
    from tiktok import autoconfig
    if JSON and '--list' in args:
        state = autoconfig.registry()
        return emit([{'id': k, 'name': e['name'], 'tenant': e.get('tenant'), 'service': e.get('service'),
                      'env': e.get('env', 'staging'), 'material': bool(e.get('material')),
                      'bundle': state['profiles'].get(k), 'selected': k == state['selected']}
                     for k, e in autoconfig.read_json(autoconfig.CATALOG)['profiles'].items()])
    return autoconfig.command(args)


def cmd_reconfig(args, entries):
    from tiktok import autoconfig
    return autoconfig.command(args, refresh=True)


COMMANDS += [
    ('autoconfig', cmd_autoconfig, 'prepare all catalog profiles from deployed snapshots',
     ['tiktok autoconfig', 'tiktok autoconfig --list', 'tiktok autoconfig --profile rtlde-staging-vod']),
    ('reconfig', cmd_reconfig, 'refresh all catalog profiles safely',
     ['tiktok reconfig', 'tiktok reconfig --profile rtlde-staging-vod']),
]
def cmd_scenario(args, entries):
    from tiktok import scenario_env
    return scenario_env.run(args)


def cmd_explore(args, entries):
    from tiktok.explorer import cli as explore
    return explore.main(args, JSON, emit)


COMMANDS.append(('explore', cmd_explore, 'one URL: the status the player gets, the node that decided it, why, and its segments', [
    'tiktok explore --start',
    'tiktok explore https://sr-m6web.live.staging.6cloud.fr/out/v1/6play/6play-6ter/cmaf_q2hyb21h/dash-short-hd.mpd --json',
    'tiktok explore /out/v1/…/hls.m3u8 --profile rtlnl-prod-live-protected+canary --edge on --expect 200',
    'tiktok explore /csm/…mpd?yo.up=… --profile P --edge on --compare --wasm after.wasm --vcl candidate.vcl',
    'tiktok explore --vector 9.0.0.1.6.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0',
]))
COMMANDS.append(('scenario', cmd_scenario, 'run a YAML Tracer scenario and optionally export a GIF', [
    'tiktok scenario run scenarios/geo-before-sid.yaml --gif',
]))
INVENTORY = os.path.join(HERE, '.local', 'inventory')          # collected TSVs (secret values), by inventory/refresh.sh
INVENTORY_FILTERS = ('tenant', 'service', 'tier', 'legacy', 'kind')


def inventory_rows(path, filters):
    """Header plus the rows whose columns contain every filter value (case-insensitive)."""
    import csv
    with open(path) as f:
        rows = list(csv.reader(f, delimiter='\t'))
    idx = {col: rows[0].index(col) for col in filters}
    return rows[:1] + [r for r in rows[1:] if all(v.lower() in r[idx[c]].lower() for c, v in filters.items())]


def sync_catalog(env):
    """delivery-catalog.json, the profiles of `env` regenerated from its fresh inventory (catalog.py)."""
    from tiktok import catalog
    path = os.path.join(HERE, 'delivery-catalog.json')
    with open(path) as f:
        current = json.load(f)
    new, changes = catalog.sync(current, INVENTORY, envs=(env,))
    for line in changes:
        say(line)
    if new != current:
        with open(path, 'w') as f:
            f.write(json.dumps(new, indent=2, ensure_ascii=False) + '\n')
    say(f'catalogue: {len(changes)} changes written to {path}' + ('; tiktok reconfig fetches the bundles' if changes else ''))
    return 0


def cmd_inventory(args, entries):
    sub = args[0] if args else 'help'
    opts = dict(a[2:].split('=', 1) for a in args[1:] if a.startswith('--') and '=' in a)
    opts.update(('env', a[2:]) for a in args[1:] if a in ('--staging', '--prod'))
    if sub == 'refresh':
        env = opts.get('env', 'staging')
        return subprocess.call([os.path.join(HERE, 'inventory', 'refresh.sh'), env]) or sync_catalog(env)
    if sub != 'show':
        return usage('inventory') or (0 if sub == 'help' else 2)
    unknown = set(opts) - {'env', *INVENTORY_FILTERS}
    if unknown:
        say(f'{RED}unknown option: --{", --".join(sorted(unknown))}{RESET}'); return 2
    path = os.path.join(INVENTORY, f"overview_{opts.pop('env', 'staging')}.tsv")
    if not os.path.exists(path):
        say(f'{RED}{path} is missing: tiktok inventory refresh --staging|--prod{RESET}')
        return emit({'error': f'{path} is missing'}, ok=False) if JSON else 1
    if JSON or not sys.stdout.isatty():           # an agent or a pipe: facts, not ftv
        header, *rows = inventory_rows(path, opts)
        return emit([dict(zip(header, r)) for r in rows])
    import csv, tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.tsv', delete=False) as f:  # mode 600, like the source
        csv.writer(f, delimiter='\t', lineterminator='\n').writerows(inventory_rows(path, opts))
    try:
        return subprocess.call(['ftv', f.name, '-s', '\\t'])
    finally:
        os.unlink(f.name)


COMMANDS.append(('inventory', cmd_inventory, 'the deployed distributions (cdn-video inventory), in ftv', [
    'tiktok inventory refresh [--prod]        re-collect every TSV (default --staging; FASTLY_API_KEY, or',
    '                                         FASTLY_API_KEY_PROD for prod, + AWS sessions), then regenerate',
    '                                         that env\'s profiles of delivery-catalog.json (name/presets/material kept)',
    'tiktok inventory show                    overview_staging.tsv in ftv, every row',
    'tiktok inventory show --tenant=hu --service=vod --tier=legacy --kind=fastly',
    '                                         each filter keeps the rows whose column contains the value',
    'tiktok inventory show --legacy=no --tier=protected   legacy=yes|no, also protected-legacy-* (tier says protected)',
    'tiktok inventory show --prod             overview_prod.tsv (after inventory refresh --prod)',
]))
MANIFEST_FILTERS = ('type', 'env', 'tenant', 'profile', 'host')


def manifest_rows(catalogue, opts):
    """The material of every catalogue profile matching opts, one row per manifest, as a URL on opts['host']."""
    rows = []
    for pid, e in sorted(catalogue.items()):
        if any(v.lower() not in str(e.get(k) or '').lower() for k, v in
               (('service', opts.get('type', '')), ('env', opts.get('env', '')), ('tenant', opts.get('tenant', '')))):
            continue
        if opts.get('profile') and pid not in opts['profile'].split(','):
            continue
        for follow_up, material in ((False, e.get('material') or {}), (True, e.get('material_follow_up') or {})):
            for kind, path in material.items():
                rows.append({'profile': pid, 'type': e.get('service'), 'kind': kind, 'follow_up': follow_up,
                             'url': f"https://{e['hosts'][opts.get('host', 'middle')]}{path}"})
    return rows


def cmd_manifests(args, entries):
    """Test manifests: the catalogue's material (offline), --check fetches them, `sweep` lists live ones in MediaPackage."""
    from tiktok.material import classify
    opts = dict(a[2:].split('=', 1) for a in args if a.startswith('--') and '=' in a)
    if args and args[0] == 'sweep':                 # read-only: MediaPackage v2 list/get, then GETs through the edge
        env = dict(os.environ, **{k.upper(): v for k, v in opts.items() if k in ('group', 'edge')})
        return subprocess.call(['bash', os.path.join(HERE, 'material', 'prod_sweep.sh' if '--prod' in args else 'live_sweep.sh')], env=env)
    if args and args[0] == 'help':
        return usage('manifests') or 0
    if args and args[0] == 'refresh':
        return manifests_refresh(args, opts)
    unknown = set(opts) - set(MANIFEST_FILTERS)
    if unknown or opts.get('host', 'middle') not in ('middle', 'cloudfront', 'fastly'):
        say(f'{RED}unknown option or host: {", ".join(sorted(unknown)) or opts["host"]}{RESET}'); return 2
    from tiktok import autoconfig
    rows = manifest_rows(autoconfig.read_json(autoconfig.CATALOG)['profiles'], opts)
    if '--check' in args:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as pool:
            for row, c in zip(rows, pool.map(lambda r: classify.classify(r['url'], timeout=10), rows)):
                row.update(c)
                if row['status'] != 200:
                    warn(f"{row['profile']} {row['kind']}: {row['status'] or row.get('error')} {row['url']}")
    if JSON or not sys.stdout.isatty():
        return emit(rows)
    for r in rows:
        check = f"{r['status']} {r.get('format', '')} " if '--check' in args else ''
        say(f"{r['profile']:<26} {r['kind']:<18} {check}{DIM if r['follow_up'] else ''}{r['url']}{RESET}")
    return 0


def manifests_refresh(args, opts):
    """Keep the material that plays, replace the rest from MediaPackage (live) or the CloudFront logs (VoD)."""
    from tiktok import autoconfig
    from tiktok.material import refresh
    unknown = set(opts) - {'type', 'env', 'tenant', 'profile', 'since'}
    if unknown:
        say(f'{RED}unknown option: --{", --".join(sorted(unknown))}{RESET}'); return 2
    catalogue = autoconfig.read_json(autoconfig.CATALOG)
    pids = sorted({r['profile'] for r in manifest_rows(catalogue['profiles'], opts)})
    result = []
    for pid in pids:
        entry, cost = catalogue['profiles'][pid], {}
        source = (lambda e=entry: refresh.live_candidates(e)) if entry['service'] == 'live' else \
                 (lambda e=entry, c=cost: refresh.vod_candidates(e, opts.get('since', '1d'), c))
        try:
            rows = refresh.refresh(entry, refresh.Cached(source))
        except (RuntimeError, subprocess.CalledProcessError, ValueError) as err:
            warn(f'{pid}: {err}'); result.append({'profile': pid, 'error': str(err)}); continue
        for where, kind, old, new, note in rows:
            entry[where][kind] = new
            if note.startswith('broken'):
                warn(f'{pid} {kind}: {note}')
        result.append({'profile': pid, 'athena': cost or None,
                       'kinds': [{'kind': k, 'note': n, 'old': o, 'new': w} for _, k, o, w, n in rows]})
        if not JSON:
            say(f"{BOLD}{pid}{RESET}" + (f"  {DIM}Athena scanned {cost.get('scanned_bytes')} bytes{RESET}" if cost else ''))
            for _, kind, old, new, note in rows:
                say(f"  {kind:<18} {note}" + (f'\n  {"":<18} {DIM}{old}{RESET}\n  {"":<18} {new}' if new != old else ''))
    changed = any(k['new'] != k['old'] for r in result for k in r.get('kinds', []))
    if '--write' in args and changed:
        with open(autoconfig.CATALOG, 'w') as f:
            f.write(json.dumps(catalogue, indent=2, ensure_ascii=False) + '\n')
        say(f'written: {autoconfig.CATALOG}')
    elif changed:
        say(f'{DIM}nothing written: add --write to update delivery-catalog.json{RESET}')
    return emit(result) if JSON else 0


COMMANDS.append(('manifests', cmd_manifests, 'test manifest URLs for VoD and live: the catalogue material, checked, or swept', [
    'tiktok manifests                         every manifest of the catalogue (delivery-catalog.json material),',
    '                                         as a URL on the middle (no token check there); offline',
    'tiktok manifests --type=vod --env=staging --tenant=rtlde    each filter is a substring of that profile field',
    'tiktok manifests --profile=rtlnl-staging-live --host=cloudfront   host: middle (default), cloudfront, fastly',
    'tiktok manifests --check                 also GET each one: status, mpd/master/variant, relative or absolute URLs',
    'tiktok manifests sweep [--group=rtlde]   every live manifest of the staging MediaPackage v2 channel groups,',
    '                                         classified (bedrock-video-staging AWS session; m6web through SR + srtoken)',
    'tiktok manifests sweep --prod --group=rtlhu --edge=edge-cf-rtlhu.live.6cloud.fr   the same on one prod group',
    'tiktok manifests refresh [--type=live] [--profile=P] [--write]   keep each manifest that plays, replace the',
    '                                         others: live from MediaPackage v2, VoD from what the CloudFront edge',
    '                                         served (one Athena SELECT per broken VoD profile, --since=1d);',
    '                                         variant, segment and DASH from USP re-read from their parent',
    '                                         (AWS sessions: bedrock-video-<env>, the tenant account); --write saves',
]))
def failure(err):
    """One line for a harness error: the Tracer's answer for an HTTP error."""
    if isinstance(err, urllib.error.HTTPError):
        return f'Tracer {err.code}: ' + err.read().decode(errors='replace')[:200].replace('\n', ' ')
    return f'{type(err).__name__}: {err}'


RUN_COLUMNS = ['vector', 'edge', 'rule', 'expected', 'observed', 'verdict', 'ms', 'case']
FINE = {'pass', 'pass (SR only)', 'n.a.'}         # every other Verdict is a violation


def cmd_matrix(args, entries):
    """Combinations through the running Tracer, judged by the Oracle (docs/matrix-plan.md)."""
    from tiktok.matrix import engine, oracle
    sub = args[0] if args else 'help'
    if sub == 'rules':
        if JSON:
            return emit({'rules': [{'id': r.id, 'hop': r.hop, 'formula': r.formula, 'note': r.note, 'outcome': r.outcome,
                                    'status': list(r.status)} for r in oracle.RULES],
                         'postconditions': [{'id': p.id, 'formula': p.formula} for p in oracle.POSTCONDITIONS]})
        say(oracle.render()); return 0
    if sub == 'gap':
        from tiktok import autoconfig
        from tiktok.ui import delivery
        from tiktok.matrix import gap
        opts = dict(a[2:].split('=', 1) for a in args[1:] if a.startswith('--') and '=' in a)
        catalogue = engine.profiles()
        if 'reference' in opts and 'target' in opts:
            try:
                pairs, unpaired = gap.pairs(catalogue, opts['reference'], opts['target'])
            except KeyError as err:
                warn(str(err)); return 2
            for k in unpaired:
                warn(f'{k}: no profile of the same kind on the other side, not compared')
        else:
            pairs = [(k.replace('-prod-', '-staging-'), k) for k, e in catalogue.items() if e.get('env') == 'prod'
                     and k.replace('-prod-', '-staging-') in catalogue and opts.get('tenant', e['tenant']) == e['tenant']]
        result = []
        for ref, tgt in pairs:
            try:
                rows = gap.compare(*(gap.facts(delivery.load_profile(autoconfig.selected_profile(p))) for p in (ref, tgt)))
            except (OSError, ValueError, KeyError) as err:
                warn(f'{ref} -> {tgt}: {err}'); continue
            result.append({'reference': ref, 'target': tgt, 'items': [
                dict(zip(('component', 'item', 'reference', 'target', 'status'), row)) for row in rows]})
            say(f'{BOLD}{tgt}{RESET} configured like {ref}: {len(rows)} items differ')
            for component, item, a, b, status in rows:
                say(f'  {status:<8} {component:<17} {item:<44} {a if a is not None else "-"}  ->  {b if b is not None else "-"}')
        return emit(result) if JSON else 0
    if sub == 'diff':
        from tiktok.matrix import diff
        files = [a for a in args[1:] if not a.startswith('--')]
        bases = next((a[7:].split(',') for a in args[1:] if a.startswith('--base=')), [None, None])
        runs = files[:2] or sorted(glob.glob(os.path.join(LOCAL, 'matrix', 'run-*.tsv')))[-2:]
        runs = runs * 2 if len(runs) == 1 else runs             # one run of two bases: base against base
        if len(runs) != 2 or len(bases) != 2:
            say('tiktok matrix diff [A.tsv [B.tsv]] [--base=ID,ID]'); return 2
        try:
            a, b = diff.load(runs[0], bases[0]), diff.load(runs[1], bases[1])
        except ValueError as err:
            warn(str(err)); return 2
        common = a.keys() & b.keys()                    # a profile one side has not run is not a move
        moves = diff.compare({k: a[k] for k in common}, {k: b[k] for k in common})
        say(f'{runs[0]} -> {runs[1]}: {sum(m[0] for m in moves)} of {len(common)} Combinations changed'
            f' ({len(a) - len(common)} only in the first, {len(b) - len(common)} only in the second)')
        for n, was, now, (rest, edge) in moves:
            say(f'{n:>7}  {was}  ->  {now}   e.g. {bases[1] or "<base>"}.{rest} {edge}')
        if JSON:
            return emit({'runs': runs, 'bases': bases, 'common': len(common), 'changed': sum(m[0] for m in moves),
                         'only_first': len(a) - len(common), 'only_second': len(b) - len(common),
                         'moves': [{'count': n, 'was': was, 'now': now, 'example': f'{bases[1] or "<base>"}.{rest}',
                                    'edge': edge} for n, was, now, (rest, edge) in moves]})
        return 0
    if sub not in ('run', 'replay') or (sub == 'replay' and len(args) < 2):
        return usage('matrix') or (0 if sub == 'help' else 2)
    import csv
    from tiktok.matrix import axes
    engine.use_tracer()
    previous = engine._call('GET', '/api/profiles')['selected']
    try:
        if sub == 'replay':
            c = engine.combination(args[1])
            why = engine.aspect_na(c['base'], engine.aspects_of(c))
            if why:
                say(f'n.a.: {why}')
                return emit({'verdict': 'n.a.', 'reason': why}) if JSON else 0
            base = engine.Base(c['base'], engine.aspects_of(c))
            request, rows = engine.request(c, base), engine.run_one(c, base, defer=True)
            bundle = base.bundle_id
            if rows[0][5] == engine.DEFERRED:           # an edge only the protected twin simulates: traced there
                bundle = rows[0][4]
                base = engine.Base(c['base'], engine.aspects_of(c), bundle=bundle)
                request, rows = engine.request(c, base), engine.run_one(c, base)
                say(f'the Stream Router picks an edge of {bundle}: traced on that bundle')
            if JSON:
                return emit({'request': request, 'bundle': bundle, 'rows': [dict(zip(RUN_COLUMNS, r)) for r in rows]})
            say(json.dumps(request, indent=1))
            for row in rows:
                say('\t'.join(map(str, row)))
            return 0
        opts = dict(a[2:].split('=', 1) for a in args[1:] if a.startswith('--') and '=' in a)
        result = matrix_run(opts)
        if result is None:
            return 2
        if JSON:
            return emit(result, ok=not result['violations'])
        return 1 if result['violations'] else 0
    finally:
        engine.restore_profile(previous)


def matrix_run(opts, plans=None):
    """One matrix run (the Tracer must run): its result, or None on bad options. plans: loaded terraform plans
    applied to every profile's bundle (tiktok check)."""
    import csv
    import itertools
    from tiktok.matrix import axes, engine
    chosen = opts['base'].split(',') if 'base' in opts else None
    unknown = set(chosen or ()) - set(engine.BASES)
    if unknown:
        say(f'unknown bases: {", ".join(sorted(unknown))} (one of {", ".join(engine.BASES)})'); return None
    try:
        aspects = dict(kv.split('=', 1) for kv in opts['aspects'].split(',')) if opts.get('aspects') else None
    except ValueError:
        say('--aspects=k=v,k=v'); return None
    if aspects and set(aspects) - set(engine.DEFAULT_ASPECTS):
        say(f'--aspects: only {", ".join(engine.DEFAULT_ASPECTS)} (the other aspects are Axes of the families)'); return None
    # default: the full plan; --aspects: those aspects on every chosen (or planned) base
    sessions = ([(b, aspects) for b in chosen or dict.fromkeys(b for b, _ in engine.plan())] if aspects
                else engine.plan(chosen))
    combos, skipped = [], []
    for b, a in sessions:
        why = engine.aspect_na(b, a)
        if why:
            skipped.append(f'{b} {a or "deployed"}: {why}')
            continue
        combos += [((b, json.dumps(a, sort_keys=True)), c) for c in engine.combinations(b, a, opts.get('rule'))]
    for line in skipped:
        warn(f'not run: {line}')
    bases = {}
    os.makedirs(os.path.join(LOCAL, 'matrix'), exist_ok=True)
    path = os.path.join(LOCAL, 'matrix', time.strftime('run-%Y%m%d-%H%M%S') + ('-plan' if plans else '') + '.tsv')
    counts, started = {}, time.monotonic()
    with open(path, 'w') as f:
        out = csv.writer(f, delimiter='\t', lineterminator='\n')
        out.writerow(RUN_COLUMNS)

        def base_of(key, **extra):
            if key not in bases:
                try:
                    bases[key] = engine.Base(key[0], json.loads(key[1]), plans=plans,
                                             **extra)
                except Exception as err:                    # every Combination of that base reports it
                    bases[key] = RuntimeError(f'base {key[0]} {key[1]}{" on " + extra["bundle"] if extra else ""}: '
                                              f'{failure(err)}')
            if isinstance(bases[key], Exception):
                raise bases[key]
            return bases[key]

        def traced(c, *key, **extra):
            try:                                            # one broken trace or base never ends the run
                return [(*r, c['case']) for r in engine.run_one(c, base_of(key, **extra), defer=not extra)]
            except Exception as err:
                return [(axes.vector(c), c.get('edge', '-'), '-', '-', failure(err), 'harness error', 0, c['case'])]

        done, on_twins = 0, 0

        def write(rows):
            for row in rows:
                out.writerow(row)
                counts[row[5]] = counts.get(row[5], 0) + 1
            print(f'\r{done}/{len(combos)} traces (+{on_twins} on twins)  '
                  + '  '.join(f'{k} {v}' for k, v in sorted(counts.items())), end='', flush=True, file=sys.stderr)

        # a session's Combinations, then the ones its Stream Router sent to an edge only the protected twin's
        # bundle simulates, traced again there (one profile switch per session): the base covers its whole infra
        for session, group in itertools.groupby(combos, key=lambda item: item[0]):
            deferred = []
            for _, c in group:
                done += 1
                rows = traced(c, *session)
                if rows[0][5] == engine.DEFERRED:
                    deferred.append((c, rows[0][4]))
                else:
                    write(rows)
            for c, twin in deferred:
                on_twins += 1
                write(traced(c, *session, twin, bundle=twin))
    took = time.monotonic() - started
    with open(path[:-len('.tsv')] + '.json', 'w') as f:
        json.dump({'revisions': [engine.run_record(b) for b in bases.values() if isinstance(b, engine.Base)], 'counts': counts,
                   'not_run': skipped, 'traces': len(combos), 'traced_again_on_twins': on_twins,
                   'seconds': round(took)}, f, indent=1)
    say(f'\n{len(combos)} traces in {took:.0f} s ({1000 * took / max(len(combos), 1):.0f} ms each) -> {path}')
    violations = set(counts) - FINE
    return {'path': path, 'traces': len(combos), 'seconds': round(took), 'counts': counts, 'violations': sorted(violations)}


def check_plan(args):
    """tiktok check --plan=…: the matrix on the deployed bundles, then on the same bundles with the plans applied;
    a violation the plans add is a regression."""
    from tiktok import autoconfig
    from tiktok.matrix import diff, engine, plan
    opts = dict(a[2:].split('=', 1) for a in args if a.startswith('--') and '=' in a)
    plans = [plan.load(p) for p in opts.pop('plan').split(',')]
    refuse, why = plan.traps(plans)
    for w in why:
        warn(w)
    if refuse:
        say(f'{RED}refused: this plan does not describe the deployed layer{RESET}')
        return emit({'refused': why}, ok=False) if JSON else 2
    catalogue, bundles = engine.profiles(), autoconfig.registry()['profiles']
    applied = {}
    for p in (opts['profile'].split(',') if 'profile' in opts else
              [k for k, e in catalogue.items() if e.get('material') and k in bundles]):
        try:
            derived, addresses = engine.plan_overlay(plans, p)
        except (OSError, ValueError, KeyError) as err:
            warn(f'{p}: {err}'); continue
        if derived:
            applied[p] = addresses
    left = sorted({c[0] for c in plan.changes(plans)} - {a for v in applied.values() for a in v})
    if left:
        warn(f'{len(left)} planned changes not simulated (not snippets, dictionaries or function code of a profile): '
             + ', '.join(left[:20]) + (' …' if len(left) > 20 else ''))
    if not applied:
        say('the plans change nothing the Tracer simulates')
        return emit({'applied': {}, 'not_simulated': left, 'new_violations': []}) if JSON else 0
    for p, addresses in applied.items():
        say(f'{BOLD}{p}{RESET} + ' + ', '.join(addresses))
    twins = sorted(set(applied) - set(engine.BASES))
    if twins:
        warn(f'not run (protected twins, reached through pools=protected, which the plan does not change): {", ".join(twins)}')
    # the deployed aspects only: the plans apply to the deployed bundle of each base
    opts.update(base=','.join(p for p in applied if p in engine.BASES), aspects='pools=deployed')
    engine.use_tracer()
    previous = engine._call('GET', '/api/profiles')['selected']
    try:
        runs = [matrix_run(opts), matrix_run(opts, plans)]
    finally:
        engine.restore_profile(previous)
    if None in runs:
        return 2
    a, b = (diff.load(r['path']) for r in runs)
    bad = lambda outcome: {part.split(' ', 1)[-1] for part in (outcome or '').split('; ') if part} - FINE
    new = sorted((k, a.get(k), b[k]) for k in b if bad(b[k]) - bad(a.get(k)))
    moves = diff.compare(a, b)
    for n, was, now, (rest, edge) in moves:
        say(f'{n:>7}  {was}  ->  {now}   e.g. {rest} {edge}')
    say(f'{GREEN}no new violation{RESET}' if not new else f'{RED}{len(new)} new violation(s){RESET}')
    for (rest, edge), was, now in new[:50]:
        say(f'  {rest} {edge}: {was or "-"}  ->  {now}')
    if JSON:
        return emit({'applied': applied, 'not_simulated': left, 'deployed_run': runs[0]['path'],
                     'planned_run': runs[1]['path'], 'moves': [{'count': n, 'was': was, 'now': now, 'example': rest,
                                                                'edge': edge} for n, was, now, (rest, edge) in moves],
                     'new_violations': [{'vector': rest, 'edge': edge, 'was': was, 'now': now}
                                        for (rest, edge), was, now in new]}, ok=not new)
    return 1 if new else 0


COMMANDS.append(('matrix', cmd_matrix, 'Combinations of the pipeline through the Tracer, judged by the Oracle', [
    'tiktok matrix run [--rule=R-ED-4] [--base=ID,…] [--aspects=k=v,…]',
    '                                         every Combination (on a private engine, or on a running Tracer). A vector is',
    '                                         base · config aspects · request · edge. Base: one of the 20',
    '                                         deployments (tenant x env x type, e.g. m6web-prod-live). Default: the',
    '                                         full plan, every configured base with material, deployed; plus',
    '                                         pools=protected and pools=twins_unused where a protected twin is',
    '                                         configured, sr_revision=main on staging.',
    '                                         --aspects=pools=protected: only that setting (sr_revision, pools).',
    '                                         Prod Fastly reads need FASTLY_API_KEY_PROD.',
    '                                         -> .local/matrix/run-<date>.tsv, one row per Combination and edge',
    'tiktok matrix replay 0.0.1.0.0.0.0.0.0.6 one Combination: its Tracer request and its Verdicts',
    'tiktok matrix diff [A.tsv [B.tsv]] [--base=ID,ID]   Verdict moves between two runs (default: the last two,',
    '                                         matched on the whole vector) or two bases (matched on the vector without',
    '                                         its base: --base=m6web-staging-live,m6web-prod-live)',
    'tiktok matrix gap [--tenant=T] [--reference=ID|ENV --target=ID|ENV]   what each prod profile lacks to be configured',
    '                                         like its staging counterpart (or like --reference): token, SID, snippets,',
    '                                         dictionaries, functions, KVS, by component; key names only',
    'tiktok matrix rules                      the Oracle rules, for review',
]))
def age(iso_or_mtime):
    """Hours since an ISO timestamp or an mtime, rounded."""
    import datetime
    then = (datetime.datetime.fromisoformat(iso_or_mtime).timestamp() if isinstance(iso_or_mtime, str)
            else iso_or_mtime)
    return round((time.time() - then) / 3600, 1)


def deployed_moves(entry, manifest):
    """What moved on the deployed service since the bundle was fetched (read-only calls), or why it is unknown."""
    from tiktok import autoconfig
    moved = []
    try:
        now = autoconfig.active_version(entry['fastly_service'], autoconfig.fastly_env_of(entry))
        was = manifest.get('versions', {}).get('fastly_version')
        if now != was:
            moved.append(f'Fastly {entry["fastly_service"]} active version {was} -> {now}')
        # a store item change (pool weights, tokensConfig) moves no Fastly version: compare the items themselves
        sr = os.path.join(os.path.dirname(manifest['_path']), 'sr.json')
        if entry.get('stream_router_store') and os.path.exists(sr):
            with open(sr) as f:
                was = json.load(f)
            now = autoconfig.stream_router_store(entry, autoconfig.fastly_env_of(entry))
            changed = sorted(k for k in set(was) | set(now) if was.get(k) != now.get(k))
            if changed:
                moved.append(f'Stream Router store {entry["stream_router_store"]} changed: {", ".join(changed)}')
        for part in ('edge', 'middle'):
            snapshot = os.path.join(os.path.dirname(manifest['_path']), f'cloudfront-{part}', 'distribution.json')
            if not entry.get(f'cloudfront_{part}') or not os.path.exists(snapshot):
                continue
            with open(snapshot) as f:
                was = json.load(f).get('LastModifiedTime')
            now = autoconfig.run(['aws', 'cloudfront', 'get-distribution', '--id', entry[f'cloudfront_{part}'],
                                  '--profile', entry['aws_profile'], '--query', 'Distribution.LastModifiedTime',
                                  '--output', 'text']).strip()
            if was and now[:19] != str(was)[:19].replace(' ', 'T'):
                moved.append(f'CloudFront {part} {entry[f"cloudfront_{part}"]} modified {now}')
    except (OSError, ValueError, RuntimeError, KeyError) as err:
        return None, str(err)
    return moved, None


def cmd_status(args, entries):
    """Freshness of what the harness knows: Explorer, profile, bundles, inventory, last matrix run."""
    from tiktok import autoconfig
    from tiktok.explorer import cli as explore
    st, state, explorer_url = trace_instance(), autoconfig.registry(), explore.server_url()
    catalogue = autoconfig.read_json(autoconfig.CATALOG)['profiles']
    profiles = []
    for pid, path in sorted(state['profiles'].items()):
        try:
            with open(os.path.join(os.path.dirname(path), 'manifest.json')) as f:
                manifest = dict(json.load(f), _path=path)
        except (OSError, ValueError):
            profiles.append({'profile': pid, 'bundle': path, 'fetched_at': None}); continue
        row = {'profile': pid, 'bundle': os.path.dirname(path), 'fetched_at': manifest.get('fetched_at'),
               'age_h': age(manifest['fetched_at']) if manifest.get('fetched_at') else None,
               'versions': manifest.get('versions', {})}
        if '--deployed' in args and pid in catalogue:
            row['moved'], row['unknown'] = deployed_moves(catalogue[pid], manifest)
            if row['moved']:
                warn(f'{pid}: deployed config moved since the fetch ({"; ".join(row["moved"])}): tiktok reconfig --profile {pid}')
        profiles.append(row)
    inventory = {os.path.basename(p)[len('overview_'):-len('.tsv')]: {'path': p, 'age_h': age(os.path.getmtime(p))}
                 for p in sorted(glob.glob(os.path.join(INVENTORY, 'overview_*.tsv')))}
    runs = sorted(glob.glob(os.path.join(LOCAL, 'matrix', 'run-*.json')))
    last = None
    if runs:
        with open(runs[-1]) as f:
            record = json.load(f)
        last = {'path': runs[-1][:-len('.json')] + '.tsv', 'age_h': age(os.path.getmtime(runs[-1])),
                'traces': record.get('traces'), 'counts': record.get('counts')}
    missing = sorted(set(catalogue) - set(state['profiles']))
    if missing:
        warn(f'{len(missing)} catalogue profiles have no bundle: {", ".join(missing)} (tiktok autoconfig)')
    stale = [p['profile'] for p in profiles if (p.get('age_h') or 0) > 24 * 7]
    if stale:
        warn(f'bundles older than a week: {", ".join(stale)} (tiktok reconfig)')
    result = {'explorer': explorer_url,
              'tracer': {'url': f"http://127.0.0.1:{st['port']}", 'pid': st['pid']} if st else None,
              'selected_profile': state['selected'], 'profiles': profiles, 'inventory': inventory,
              'last_run': last, 'catalogue_without_bundle': missing}
    if JSON:
        return emit(result)
    say(f"{BOLD}Explorer{RESET}  " + (explorer_url or f'{DIM}not running (tiktok explore --start){RESET}'))
    if st:
        say(f"{BOLD}Tracer{RESET}    {result['tracer']['url']}  {DIM}(optional: the matrix uses it, else a private engine){RESET}")
    say(f"{BOLD}Profile{RESET}   {state['selected'] or '-'}")
    say(f'{BOLD}Bundles{RESET}' + ('' if '--deployed' in args else f'   {DIM}(--deployed: compare with what is deployed now){RESET}'))
    for p in profiles:
        drift = ('  moved: ' + '; '.join(p['moved']) if p.get('moved') else '  deployed unchanged' if p.get('moved') == []
                 else f"  {DIM}deployed unknown: {p['unknown'][:80]}{RESET}" if p.get('unknown') else '')
        say(f"  {p['profile']:<36} {p.get('age_h', '?'):>6} h{drift}")
    for env, inv in inventory.items():
        say(f"{BOLD}Inventory{RESET} {env:<8} {inv['age_h']} h  {DIM}{inv['path']}{RESET}")
    if last:
        say(f"{BOLD}Last run{RESET}  {last['age_h']} h  {last['traces']} traces  "
            + '  '.join(f'{k} {v}' for k, v in sorted((last['counts'] or {}).items())) + f"\n          {DIM}{last['path']}{RESET}")
    return 0


COMMANDS.append(('status', cmd_status, 'freshness: Explorer, selected profile, age of each bundle, inventory and last run', [
    'tiktok status                  what the harness knows and how old it is',
    'tiktok status --deployed       also warn when the deployed version moved since the fetch (Fastly active',
    '                               version, CloudFront LastModifiedTime; read-only calls, AWS + Fastly sessions)',
    'tiktok status --json           the same as one JSON object (every command of the guide takes --json)',
]))


CDN_EXPERT = os.path.join(os.environ.get('CDN_VIDEO', os.path.expanduser('~/Documents/cdn-video')), 'scripts', 'cdn-expert')


def answered(timeline):
    """The step of a lane that decided its answer: the first one that blocked, else the last before the player."""
    stages = [st for st in timeline if st.get('hop') != 'player'] or timeline
    st = next((st for st in stages if st.get('status') != 'ok'), stages[-1] if stages else {})
    return {k: st.get(k) for k in ('hop', 'part', 'title', 'summary', 'rule', 'sources')}


def incident_trace(profile, body):
    """{stream_router, chosen_host, tier, edges: {edge: status + the step that answered}, notes} of one trace."""
    from tiktok.matrix import engine
    engine.ensure_profile(profile)
    t = engine._call('POST', '/api/trace', body)
    return {'stream_router': t['stream_router'].get('status'), 'chosen_host': t.get('chosen_host'), 'tier': t.get('tier') or 'nominal',
            'sid': t['sid']['present'], 'notes': t.get('notes'),
            'edges': {edge: dict(answered(t['timelines'].get(edge) or []), status=o.get('status'))
                      for edge, o in (t.get('outcome') or {}).items()}}


def incident_logs(entry, core, since):
    """What CloudFront, Fastly (Athena) and Stream Router (New Relic) logged for that path: {source: text}."""
    env, tenant, like = entry.get('env', 'staging'), entry['tenant'], core.replace("'", '')
    commands = {
        'cloudfront': ['bash', 'athena.sh', 'cf', tenant, env, '--project', entry['hosts']['cloudfront'],
                       '--last', since, '--preset', 'status', '--where', f"uri LIKE '%{like}'"],
        'fastly': ['bash', 'athena.sh', 'fastly', tenant, env, '--project', entry['hosts']['fastly'],
                   '--last', since, '--preset', 'status', '--where', f"url LIKE '%{like}%'"],
        'stream_router': ['python3', 'nrql.py', tenant, env, '--preset', 'status', '--since', since,
                          '--where', f"path LIKE '%{like}'"],
    }
    out = {}
    for source, command in commands.items():          # read-only queries (Athena SELECT, NRQL)
        try:
            r = subprocess.run(command, cwd=CDN_EXPERT, capture_output=True, text=True, timeout=300)
            out[source] = (r.stdout if r.returncode == 0 else f'exit {r.returncode}: {r.stderr.strip()[-300:]}').strip()
        except (OSError, subprocess.TimeoutExpired) as err:
            out[source] = f'{type(err).__name__}: {err}'
    return out


def cmd_incident(args, entries):
    """A real URL traced on its profile's deployed config, crossed with the logs, what moved, and staging."""
    from tiktok import autoconfig
    from tiktok.matrix import engine
    from tiktok.ui import delivery
    opts = dict(a[2:].split('=', 1) for a in args if a.startswith('--') and '=' in a)
    url = next((a for a in args if not a.startswith('--')), None)
    if not url:
        return usage('incident') or 2
    parts = urllib.parse.urlsplit(url)
    catalogue, bundles = engine.profiles(), autoconfig.registry()['profiles']
    hosts_of = lambda e: (set(e.get('request_hosts', [])) | set(e.get('entry_points', {}))
                          | set((e.get('hosts') or {}).values()) | set((e.get('legacy_hosts') or {}).values()))
    matches = sorted((k for k, e in catalogue.items() if parts.hostname in hosts_of(e) and k in bundles),
                     key=lambda k: catalogue[k].get('env') != 'prod')
    profile = opts.get('profile') or (matches[0] if matches else None)
    if not profile:
        say(f'no profile with a bundle serves {parts.hostname} (tiktok autoconfig --list, --profile=ID)'); return 2
    entry = catalogue[profile]
    core = re.sub(r'^/eyJ[^/]*', '', parts.path)      # an edge URL carries the SID first: the content path follows
    entry_host = parts.hostname in delivery.entry_points(entry)
    body = ({'path': url} if entry_host else {'path': core, 'query': parts.query, 'route': 'direct'})
    if not entry_host:
        warn(f'{parts.hostname} is an edge, not an entry point: traced from the Stream Router entry with {core}')
    result = {'url': url, 'profile': profile}
    engine.use_tracer(real=True)
    previous = engine._call('GET', '/api/profiles')['selected']
    try:
        result['trace'] = incident_trace(profile, dict(body, origin='real'))
        twin = profile.replace('-prod-', '-staging-')
        if twin != profile and twin in bundles:
            staging = incident_trace(twin, {'path': core, 'query': parts.query if entry_host else '', 'route': 'direct', 'origin': 'real'})
            shape = lambda t: (t['stream_router'], {e: v['status'] for e, v in t['edges'].items()})
            result['staging'] = dict(staging, profile=twin, same=shape(staging) == shape(result['trace']))
    except Exception as err:
        say(failure(err))
        return emit(dict(result, error=failure(err)), ok=False) if JSON else 1
    finally:
        engine.restore_profile(previous)
    try:
        with open(os.path.join(os.path.dirname(bundles[profile]), 'manifest.json')) as f:
            manifest = dict(json.load(f), _path=bundles[profile])
        result['fetched_at'] = manifest.get('fetched_at')
        result['moved'], unknown = deployed_moves(entry, manifest)
        if unknown:
            warn(f'deployed config unknown: {unknown[:120]}')
    except (OSError, ValueError) as err:
        warn(f'bundle manifest: {err}')
    if '--no-logs' not in args:
        result['logs'] = incident_logs(entry, core, opts.get('since', '1h'))
    if JSON:
        return emit(result)
    t = result['trace']
    say(f"{BOLD}{profile}{RESET}  Stream Router {t['stream_router']} -> {t['chosen_host'] or '-'} ({t['tier']}, SID {'yes' if t['sid'] else 'no'})")
    for edge, a in t['edges'].items():
        say(f"  {edge:<10} {a['status']}  answered by {a['hop']} {a['part'] or ''}: {a['title']}  {DIM}{a['summary'] or ''}{RESET}"
            + (f"\n             rule {' '.join(map(str, a['rule'].values())) if isinstance(a['rule'], dict) else a['rule']}"
               if a.get('rule') else ''))
    if 'staging' in result:
        st = result['staging']
        say(f"{BOLD}staging{RESET}   {st['profile']}: " + ('same answers' if st['same'] else
            f"differs: SR {st['stream_router']}, " + ', '.join(f"{e} {v['status']}" for e, v in st['edges'].items())))
    if result.get('moved') is not None:
        say(f"{BOLD}moved{RESET}     since the fetch ({result.get('fetched_at')}): " + ('; '.join(result['moved']) or 'nothing')
            + (f'  -> tiktok reconfig --profile {profile}' if result['moved'] else ''))
    for source, text in (result.get('logs') or {}).items():
        say(f"{BOLD}{source} logs{RESET} ({opts.get('since', '1h')})\n" + textwrap.indent(text or '(empty)', '  '))
    return 0


COMMANDS.append(('incident', cmd_incident, 'a real URL: traced on its deployed config, logs, what moved, staging', [
    'tiktok incident URL [--since=1h] [--profile=ID] [--no-logs]',
    '                                         the profile serving the URL\'s host (prod first) traced on the Tracer',
    '                                         (real origins), the step that answered on each edge (hop, rule, source),',
    '                                         the same path on the staging twin, what moved on the deployed services',
    '                                         since the bundle\'s fetch, and the CloudFront / Fastly (Athena) and Stream',
    '                                         Router (New Relic) logs of that path (cdn-video scripts/cdn-expert).',
    '                                         Needs AWS sessions and NEWRELIC_API_KEY (the engine starts by itself).',
]))


def cmd_canary(args, entries):
    """The protected-edge canary in prod: one judged sample (phase, alerts, traffic), or one per interval."""
    import time
    from tiktok.ui import canary_api
    opts = dict(a[2:].split('=', 1) for a in args if a.startswith('--') and '=' in a)
    name, every = opts.get('name', canary_api.DEFAULT), int(opts.get('watch', 0))
    directory = os.path.join(LOCAL, 'canary')
    if 'load' in opts:
        return canary_load(opts.get('name', 'videoland-staging-live'), int(opts['load']), float(opts.get('minutes', 15)),
                           float(opts.get('no-sid', 0)))
    redraw = every and not JSON and sys.stdout.isatty()     # a terminal: one screen; a pipe or a file: appended
    while True:
        try:
            s = canary_api.sample(directory, name, force=True)
        except KeyError as err:
            warn(str(err)); return 2
        j = s['judgement']
        if JSON and not every:
            return emit(s, ok=not any(a['level'] == 'stop' for a in j['alerts']))
        if redraw:
            print('\033[H\033[2J', end='')
        say(canary_table(s, j))
        for a in j['alerts']:
            say(f"  {RED + 'STOP' if a['level'] == 'stop' else YELLOW + 'warn'}{RESET} {a['text']}")
        if not every:
            return 1 if any(a['level'] == 'stop' for a in j['alerts']) else 0
        time.sleep(every)


def canary_load(name, viewers, minutes, no_sid=0.0):
    """The load test of a staging canary: the requests per host and status every 30 s, then the total."""
    from tiktok.ui import canary_api

    def show(counts):
        by_host = {}
        for (host, status), n in sorted(counts.items(), key=str):
            by_host.setdefault(host, []).append(f'{status} {n}')
        say('\n'.join(f'  {host:<64}{"  ".join(v)}' for host, v in sorted(by_host.items())) + '\n')
    say(f"{viewers} players for {minutes:g} min on {name} (User-Agent {canary_api.UA_LOAD}); screen: /canary.html"
        + (f"\n{no_sid:g} % of the requests on the protected edges are copied without the SID: 403 if the check is on"
           if no_sid else ''))
    try:
        counts = canary_api.load(name, viewers, minutes, report=show, no_sid=no_sid)
    except (KeyError, ValueError) as err:
        warn(str(err)); return 2
    except KeyboardInterrupt:
        say('stopped'); return 130
    say(f'{BOLD}total{RESET}'); show(counts)
    return 0


def canary_table(s, j):
    """The header line and one row per edge of a judged canary sample ('-' = not that edge's, '?' = cannot read)."""
    at = datetime.datetime.fromisoformat(s['at']).strftime('%Y-%m-%dT%H:%MZ')
    cell = lambda v, fmt='{}': '?' if v is None else fmt.format(v)
    num = lambda v: cell(v, '{:,}').replace(',', ' ')
    from tiktok.ui import canary_api
    least = canary_api.CANARIES[s['canary']]['min_requests']
    flag = lambda v, yes, no: '?' if v is None else (yes if v else no)
    head = (f"{'':28}{'SID':>4}{'weight':>8}{'share':>9}{'switch':>8}{'requests':>10}{'403 %':>7}{'5xx %':>7}"
            f"{'window':>8}")
    lines = [f"{BOLD}{at}{RESET}  phase {j['phase']}   configured {cell(j['share_configured'], '{:g}')} % "
             f"on pool {(s.get('sr') or {}).get('pool', 'default')} (legacy {cell(j.get('share_configured_legacy'), '{:g}')} %)", head]
    for cdn, sides in j['edges'].items():
        window = (j['cdn'].get(cdn) or {}).get('window_min')
        for side in ('normal', 'protected'):
            e, protected = sides[side], side == 'protected'
            delta = (j['cdn'].get(cdn) or {}).get('delta_403')
            lines.append(
                f"{cdn:<18}{side:<10}{flag(e['sid'], '✓', '-'):>4}"
                f"{cell(e['weight']):>8}{cell(e['share'], '{:.1f} %'):>9}"
                f"{(flag(e['switch'], 'on', 'off') if protected else '-'):>8}{num(e['requests']):>10}"
                f"{cell(e['rate_403'], '{:.2f}'):>7}{cell(e['rate_5xx'], '{:.2f}'):>7}{cell(window, '{} min'):>8}"
                + (f"   Δ403 {delta:+.2f}" + (f" ({e['label']})" if e['label'] != '403' else '')
                   + (f"  not judged: < {least} requests" if (e['requests'] or 0) < least else '')
                   if protected and delta is not None else ''))
    st = j.get('sr_tokens') or {}
    if st.get('origins'):
        mode = (s.get('sr') or {}).get('tokens_mode') or '?'
        verb = 'would refuse' if mode == 'report' else 'refused'
        lines.append(f"SR srtoken, mode {mode}, last {st['window_min']} min{'':10}{'viewers':>9}{verb:>14}{'no token':>10}")
        for o in st['origins'][:10]:
            lines.append(f"  {o['name'][:48]:<48}{o['ips']:>9}{o['refused_pct']:>12.1f} %{o['missing_pct']:>8.1f} %")
    elif st.get('error'):
        lines.append(f"SR srtoken: cannot read ({st['error'][:80]})")
    return '\n'.join(lines)


COMMANDS.append(('canary', cmd_canary, 'the protected-edge canary in prod: phase from the controls, traffic, stop alerts', [
    'tiktok canary [--name=N]       one sample of videoland-prod-live (default; m6web-prod-live): phase, a table per edge, alerts (exit 1 on a STOP)',
    'tiktok canary --watch=60       the table each minute (a terminal: redrawn; a pipe: appended); screen: /canary.html',
    'tiktok canary --json           the sample as JSON (the history: .local/canary/<canary>.jsonl)',
    'tiktok canary --load=20 [--minutes=15] [--no-sid=2] [--name=videoland-staging-live]',
    '                               a load test, staging only: 20 pseudo-players (SR, then the edge it gives: master,',
    '                               playlists, segments), 1 in 3 on each SR entry point; the CDN metrics see them on the screen',
    '                               --no-sid=2: 2 % of the requests on the protected edges copied without the SID (403s: a STOP)',
    '                               read-only: FASTLY_API_KEY_PROD + the AWS session of the tenant profile',
]))


def cmd_notes(args, entries):
    from tiktok import notes
    get = lambda k: next((a.split('=', 1)[1] for a in args if a.startswith(f'--{k}=')), None)  # noqa: E731
    line = lambda n: f'  {BOLD}[{n["kind"]}] {n["id"]}{RESET}\n    ' + n['text'].replace('\n', '\n    ') + (  # noqa: E731
        f'\n    {DIM}{n["ref"]}{RESET}' if n.get('ref') else '')
    if args[:1] == ['show']:
        found = [n for n in notes.load() if n['id'] in args[1:]]
        if JSON:
            return emit(found, ok=bool(found))
        for n in found:
            say(line(n) + f'\n    {DIM}for: {", ".join(n["for"])}  scope: {n.get("scope", {})}  when: {n.get("when", "-")}{RESET}')
        return 0 if found else say(f'{RED}no note {" ".join(args[1:])}{RESET}') or 1
    if not get('for'):
        if JSON:
            return emit({'topics': notes.index()})
        say(f'{BOLD}Notes per topic{RESET} {DIM}(tiktok notes --for="CMD")'f'{RESET}')
        for t, n in notes.index().items():
            say(f'  {t:<22}{n}')
        return 0
    found = notes.applicable(get('for'), cwd=get('cwd'), kinds=get('kind').split(',') if get('kind') else None,
                             given={k: get(k) for k in notes.SCOPES})
    if JSON:
        return emit([notes.compact(n) for n in found])
    for n in found:
        say(line(n))
    return 0


COMMANDS.append(('notes', cmd_notes, 'what to know before a command: musts, gotchas, how and why, for that scope and state', [
    'tiktok notes                                   the topics and how many notes each has',
    'tiktok notes --for="terraform plan" [--kind=must,gotcha] [--repo=… --tenant=… --env=… --layer=…] [--cwd=DIR]',
    '                                               the notes for that command line (scope read from it and DIR)',
    'tiktok notes show ID                           one note in full',
]))

BY_NAME = {name: (fn, summary, examples) for name, fn, summary, examples in COMMANDS}
STARTS_SERVERS = {'run', 'last', 'all'}
ALIASES = {'--last': 'last', '--matrix': 'coverage', '--plan': 'plan', '--check': 'check',
           '-h': 'help', '--help': 'help'}


def inventory_filter_values():
    """What each `inventory show` filter can match, read from every collected overview_<env>.tsv."""
    import csv, glob
    envs = sorted(os.path.basename(p)[len('overview_'):-len('.tsv')]
                  for p in glob.glob(os.path.join(INVENTORY, 'overview_*.tsv')))
    say(f'\n{BOLD}Filter values{RESET}')
    say(f'  --{"env":<9}' + (', '.join(envs) or f'{DIM}none collected yet{RESET}') + f'  {DIM}(or --staging / --prod){RESET}')
    for env in envs:
        with open(os.path.join(INVENTORY, f'overview_{env}.tsv')) as f:
            rows = list(csv.DictReader(f, delimiter='\t'))
        for col in INVENTORY_FILTERS:
            say(f'  --{col:<9}{DIM}{env}:{RESET} ' + ', '.join(sorted({r[col] for r in rows})))


# What an agent starting without context runs, by situation: the single source of `tiktok` and `tiktok guide`.
GUIDE = [
    ('Get oriented', 'what is deployed, where, and what the matrix last said', [
        ('tiktok status [--deployed]', 'Explorer up, selected profile, age of bundles, inventory and last run; what moved since'),
        ('tiktok inventory show [--prod] --tenant=de --service=live', 'every deployed SR, proxylegacy, Fastly and CloudFront edge, in ftv'),
        ('tiktok autoconfig --list', 'the delivery profiles (tenant x type x env) the Tracer and the matrix run on'),
        ('tiktok matrix rules', 'what the pipeline must answer (the Oracle), rule by rule'),
        ('tiktok manifests --type=vod --check', 'real VoD or live manifest URLs per profile, fetched now (sweep: every live one)'),
        ('tiktok explore --start', 'the UI on http://127.0.0.1:7690/: Explorer, /matrix.html, /canary.html, /rules.html'),
    ]),
    ('Debug one request or an incident', 'a 403, a 404, a wrong edge, a missing SID', [
        ('tiktok incident URL [--since=1h]', 'a real URL on its deployed config: the step that answered, logs, what moved, staging'),
        ('tiktok explore URL [--profile m6web-prod-live]', 'the request on the deployed config of that base: verdict, deciding node, hops'),
        ('tiktok matrix replay VECTOR', 'one Combination of a run: its Tracer request and its Verdict'),
        ('tiktok sid --check', 'exchange an srtoken for the SID Stream Router issues'),
        ('tiktok follow', 'walk one real request hop by hop up to the manifest'),
    ]),
    ('Change code or config of the pipeline', 'VCL snippet, edge function, Stream Router config', [
        ('tiktok matrix run --base=m6web-staging-live --aspects=pools=deployed', 'the baseline: every Combination on one base as deployed'),
        ('tiktok run', 'the declared cases (unit level, local servers)'),
        ('tiktok check --plan=PLAN.json', 'a terraform plan judged before it is deployed: "no new violation" or the list'),
        ('tiktok matrix run --base=m6web-staging-live --aspects=sr_revision=main', 'the same base on stream-router origin/main'),
        ('tiktok matrix diff BEFORE.tsv AFTER.tsv', 'what the change moved between two runs: a new violation is a regression'),
    ]),
    ('Roll out to prod', 'what prod lacks, and whether prod configured like staging passes', [
        ('tiktok matrix gap [--tenant=T]', 'what each prod profile lacks to be configured like staging, by component'),
        ('tiktok matrix run --base=m6web-prod-live --aspects=pools=protected', 'prod with every pool on the protected edges'),
        ('tiktok matrix diff STAGING.tsv PROD.tsv --base=m6web-staging-live,m6web-prod-live', '0 changes: the gap list is all prod needs'),
        ('tiktok canary --watch=60', 'during the canary: phase from the controls, traffic, STOP alerts (screen /canary.html: smoke test)'),
    ]),
    ('Refresh what the harness knows', 'after a deploy, or when a bundle is old', [
        ('tiktok inventory refresh --staging|--prod', 'FASTLY_API_KEY(_PROD) + AWS sessions; updates delivery-catalog.json'),
        ('tiktok reconfig', 'refetch every profile bundle (the matrix screen: "refresh deployed config")'),
    ]),
]
GUARDRAILS = guardrails.TEXT


def guide(detail=False):
    if JSON:
        from tiktok import notes
        return emit({'sections': [{'title': t, 'why': w, 'steps': [{'command': c, 'answers': a} for c, a in s]}
                                  for t, w, s in GUIDE],
                     'commands': {name: summary for name, _, summary, _ in COMMANDS},
                     'musts': [notes.compact(n) for n in notes.global_musts()],
                     'notes': 'tiktok notes --for="CMD" --json before a command; tiktok notes show ID',
                     'topics': notes.index()})
    say(f'{BOLD}Start here{RESET} {DIM}(tiktok guide: the same with what each command answers; agents: add --json){RESET}')
    for title, why, steps in GUIDE:
        say(f'  {BOLD}{title}{RESET} {DIM}— {why}{RESET}')
        for command, answer in steps:
            say(f'    {command}' + (f'\n      {DIM}{answer}{RESET}' if detail else ''))
    say(f'  {RED}Guardrails{RESET} {GUARDRAILS}')
    say(f'  {BOLD}Before a command{RESET} tiktok notes --for="terraform plan" {DIM}(what to know: musts, gotchas, how, why){RESET}\n')
    return 0


# notes that refuse the command instead of explaining it (the guardrails no agent may cross)
DENY = {'never-apply', 'fastly-profile-list'}


def hook(event):
    """The Claude Code hooks of stream-router and cdn-video (.claude/settings.json): orient a session at start,
    and before a Bash command add what to know about it (must and gotcha notes), refusing a guardrail breach;
    before a Write or Edit, the same notes for the commands the file holds, never refused (a human runs them)."""
    from tiktok import notes
    if event == 'session-start':
        run = lambda *a: json.loads(subprocess.run([sys.executable, os.path.join(HERE, 'cli.py'), *a, '--json'],  # noqa: E731
                                                   capture_output=True, text=True, timeout=80).stdout or 'null')
        try:
            status, guide_ = run('status', '--deployed'), run('guide')
        except (subprocess.TimeoutExpired, ValueError) as err:
            status, guide_ = {'error': str(err)}, None
        st = (status or {}).get('result') or {}
        compact = {
            'read': 'The knowledge of this project is served by tiktok: before a terraform, fastly, aws, git push or '
                    'gh pr command, the must/gotcha notes for it are added here. tiktok notes --for="CMD" for more.',
            'status': {'tracer': st.get('tracer'), 'selected_profile': st.get('selected_profile'),
                       'profiles': [{k: (str(p[k])[:80] if k == 'unknown' else p[k]) for k in ('profile', 'age_h', 'moved', 'unknown')
                                     if p.get(k) is not None} for p in st.get('profiles') or []],
                       'last_run': st.get('last_run'), 'warnings': (status or {}).get('warnings'),
                       'notes': (status or {}).get('notes')},
            'guide': {k: (guide_ or {}).get('result', {}).get(k) for k in ('commands', 'musts', 'topics', 'notes')},
        }
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart',
                                                 'additionalContext': json.dumps(compact, ensure_ascii=False, separators=(',', ':'))}}))
        return 0
    if event in ('pre-bash', 'pre-write'):
        payload = json.load(sys.stdin)
        tool_input = payload.get('tool_input') or {}
        # pre-write: the commands a file (runbook, script) will hold, for a human to run later
        command = tool_input.get('command') or tool_input.get('content') or tool_input.get('new_string') or ''
        found = notes.applicable(command, cwd=payload.get('cwd'), kinds=['must', 'gotcha'])
        if not found:
            return 0
        text = '\n'.join(f'[{n["kind"]}] {n["id"]}: {" ".join(n["text"].split())}' + (f' ({n["ref"]})' if n.get('ref') else '')
                         for n in found)
        what = 'command' if event == 'pre-bash' else 'file: apply them to the commands it holds'
        out = {'hookEventName': 'PreToolUse', 'additionalContext': f'tiktok notes for this {what}:\n{text}'}
        denied = [n['id'] for n in found if n['id'] in DENY and event == 'pre-bash']
        if denied:
            out.update(permissionDecision='deny', permissionDecisionReason=f'refused by tiktok ({", ".join(denied)}):\n{text}')
        print(json.dumps({'hookSpecificOutput': out}, ensure_ascii=False))
        return 0
    say('tiktok hook session-start|pre-bash|pre-write (Claude Code hooks, JSON on stdin and stdout)')
    return 2


def usage(command=None):
    if command and command in BY_NAME:
        _, summary, examples = BY_NAME[command]
        say(f'{BOLD}tiktok {command}{RESET} — {summary}\n')
        for example in examples:
            say(f'  {example}')
        if command == 'inventory':
            inventory_filter_values()
        if command in ('run', 'last', 'all', 'follow'):
            say(f'\n{BOLD}Options{RESET}\n{FLAGS}')
        return 0
    say(f'{BLUE}tiktok{RESET} — the harness of the streaming pipeline (player -> proxylegacy -> Stream Router -> '
        f'Fastly / CloudFront edge -> middle -> origin): reproduce, judge and compare its deployed config\n')
    say(cases.DIAGRAM + '\n')
    guide()
    for name, _, summary, _ in COMMANDS:
        say(f'  {BOLD}{name:<10}{RESET}{summary}')
    say(f'\n{BOLD}Examples{RESET}')
    for example in ('tiktok run', 'tiktok run cf --proxy', 'tiktok cases expired', 'tiktok coverage'):
        say(f'  {example}')
    say(f'\n{DIM}tiktok help COMMAND for one command and its options{RESET}')
    return 0


# ---------------------------------------------------------------- interactive session
def interactive(s, entries):
    cat = cases.groups(entries)
    adopt_leftovers()
    s = prompt_settings(s)
    s['tests'] = pick_tests(cat, s.get('tests'))
    s = reconcile(s, entries)
    save_settings(s)
    if not yes_no('\nStart?', True):
        say('bye'); return 0
    rc = run(s, entries)
    while True:
        c = choose('Next', [
            ('run again with the same settings', ''),
            ('change the case selection', ''),
            ('change the settings', ''),
            ('show the coverage matrix', 'token x fault x validator, including the gaps'),
            ('follow one request hop by hop up to the manifest', 'needs the servers kept running' if not s['keep'] else ''),
            ('quit', ''),
        ], 6 if rc == 0 else 1)
        if c == 1:
            rc = run(s, entries)
        elif c == 2:
            s['tests'] = pick_tests(cat, s['tests']); s = reconcile(s, entries); save_settings(s); rc = run(s, entries)
        elif c == 3:
            s = reconcile(prompt_settings(s), entries); save_settings(s); rc = run(s, entries)
        elif c == 4:
            say('')
            say(cases.render_matrix(entries))
        elif c == 5:
            if not s['keep']:
                say(f'{YELLOW}servers are stopped after each run; enable "keep running" in the settings first{RESET}')
            else:
                follow(s)
        else:
            if leftovers() and leftovers()['running']:
                say('')
                stop_servers()
            return rc


def main():
    global JSON, COMMAND_LINE
    argv = sys.argv[1:]
    JSON = '--json' in argv
    argv = [a for a in argv if a != '--json']
    name = ALIASES.get(argv[0], argv[0]) if argv else 'help'
    if name not in ('notes', 'guide', 'help', 'hook'):
        COMMAND_LINE = 'tiktok ' + ' '.join(shlex.quote(a) for a in [name] + argv[1:])
    args = argv[1:]
    if name == 'help':
        return usage(args[0] if args else None)
    if name == 'guide':
        return guide(detail=True)
    if name == 'hook':
        return hook(args[0] if args else None)
    if name == 'notes':
        return cmd_notes(args, [])
    if name not in BY_NAME:
        say(f'{RED}unknown command: {name}{RESET}')
        return usage() or 2
    entries, orphans = cases.collect()
    for orphan in orphans:
        say(f'{YELLOW}{orphan} carries no @case declaration: it runs but appears in no menu{RESET}')
    if name in STARTS_SERVERS and '--keep' not in args:
        # Quitting a run must never leave servers behind — but a command that starts none has no
        # business stopping the ones a --keep run left for follow.sh, `sid --local` or a curl, and
        # an explicit --keep on the command line is a request to outlive this process.
        atexit.register(stop_servers, True)
    return BY_NAME[name][0](args, entries)


if __name__ == '__main__':
    sys.exit(main())
