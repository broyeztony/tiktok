"""Atomic notes on the video stack (knowledge/notes.yaml): served by `tiktok notes`, the `notes` field of every
`--json` answer and the agent hooks. A note says one thing, for given commands, in a given scope, when a state holds."""
import fnmatch
import os
import re
import shlex
import subprocess

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
FILE = os.path.join(HERE, 'knowledge', 'notes.yaml')
KINDS = ('must', 'gotcha', 'how', 'why')
SCOPES = ('repo', 'tenant', 'env', 'layer')
ENVS = ('dev', 'integration', 'staging', 'prod')
# external commands a note may be `for`; tiktok subcommands are checked against cli.COMMANDS
TOOLS = {'terraform', 'tfplan', 'tfapply', 'fastly', 'aws', 'git', 'gh', 'pnpm', 'npm', 'go', 'tinygo', 'falco',
         'mysql', 'curl', 'tiktok'}
ROOTS = {'tiktok': HERE,
         'stream-router': os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')),
         'cdn-video': os.environ.get('CDN_VIDEO', os.path.expanduser('~/Documents/cdn-video'))}
MAX_LINES, MAX_GLOBAL_MUST = 3, 10


# ---------------------------------------------------------------- the file
def _scalar(v):
    v = v.strip()
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in '"\'' else v


def _value(v):
    if v.startswith('['):
        return [_scalar(x) for x in v[1:-1].split(',') if x.strip()]
    if v.startswith('{'):
        return {k.strip(): _value(x.strip()) for k, _, x in (p.partition(':') for p in re.split(r',\s*(?![^\[]*\])', v[1:-1])) if k.strip()}
    return _scalar(v)


def parse(text):
    """The YAML subset notes.yaml is written in: a list of flat mappings whose values are scalars, [flow lists],
    {flow: maps} or `|` blocks indented by 4.
    shortcut: not a YAML parser (no PyYAML on the system python the hooks run); upgrade if notes need more YAML."""
    notes, block, key = [], None, None
    for raw in text.splitlines():
        if block is not None and (raw.startswith('    ') or not raw.strip()):
            block.append(raw[4:])
            continue
        if block is not None:
            notes[-1][key], block = '\n'.join(block).strip(), None
        if not raw.strip() or raw.lstrip().startswith('#'):
            continue
        line = raw.strip()
        if raw.startswith('- '):
            notes.append({})
            line = raw[2:].strip()
        key, _, v = line.partition(':')
        key, v = key.strip(), v.strip()
        if v == '|':
            block = []
        else:
            notes[-1][key] = _value(v)
    if block is not None:
        notes[-1][key] = '\n'.join(block).strip()
    return notes


def load(path=FILE):
    with open(path) as f:
        return parse(f.read())


# ---------------------------------------------------------------- the command an agent is about to run
HEREDOC = re.compile(r"(<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*)\n.*?\n[ \t]*\3[ \t]*(?=\n|$)", re.S)
OPERATORS = ';&|()\n'


def _commands(command):
    """The simple commands of a shell line: heredoc bodies and quoted text are data, never commands."""
    lex = shlex.shlex(HEREDOC.sub(r'\1', command), posix=True, punctuation_chars=OPERATORS)
    lex.whitespace, lex.whitespace_split, lex.commenters = ' \t\r', True, ''
    words = []
    try:
        for token in lex:
            if token and set(token) <= set(OPERATORS):
                yield words
                words = []
            else:
                words.append(token)
    except ValueError:                            # unbalanced quote: what was read so far
        pass
    yield words


def segments(command):
    """(words without flags, all words) of each simple command of a shell line, env assignments dropped."""
    for words in _commands(command):
        while words and re.match(r'^[A-Za-z_]\w*=', words[0]):
            words.pop(0)
        while words and words[0] in ('!', 'sudo', 'command', 'exec', 'time', 'env'):
            words.pop(0)
        if words:
            yield [os.path.basename(words[0])] + [w for w in words[1:] if not w.startswith('-')], words


def git_root(path):
    while path and path != os.path.dirname(path):
        if os.path.exists(os.path.join(path, '.git')):
            return path
        path = os.path.dirname(path)
    return None


def context(command, cwd=None, given=None):
    """What the command is about: repo, layer, workspace (-> tenant, env), and the directory it runs in."""
    ctx = {'command': command, 'cwd': cwd or os.getcwd()}
    for plain, words in segments(command):
        if plain[0] == 'cd' and len(plain) > 1:
            ctx['cwd'] = os.path.normpath(os.path.join(ctx['cwd'], os.path.expanduser(plain[1])))
        if plain[0] in ('tfplan', 'tfapply') and len(plain) > 1:
            ctx['layer'] = plain[1]
            if len(plain) > 2:
                ctx['workspace'] = plain[2]
        if plain[:3] == ['terraform', 'workspace', 'select'] and len(plain) > 3:
            ctx['workspace'] = plain[3]
        for w in words:
            m = re.search(r'(?:\.cloud/terraform/|^-chdir=(?:.*/)?)(\d\d_[a-z_]+)', w)
            if m:
                ctx['layer'] = m.group(1)
            m = re.match(r'(?:-var-file=)?vars/([\w-]+)\.tfvars$', w)
            if m:
                ctx['workspace'] = m.group(1)
    m = re.search(r'/\.cloud/terraform/(\d\d_[a-z_]+)', ctx['cwd'])
    if m and 'layer' not in ctx:
        ctx['layer'] = m.group(1)
    root = git_root(ctx['cwd'])
    if root:
        ctx['root'], ctx['repo'] = root, os.path.basename(root)
    ws = ctx.get('workspace', '')
    if ws:
        parts = ws.removeprefix('fastly-').split('-')
        if parts[-1] in ENVS:
            ctx['tenant'], ctx['env'] = '-'.join(parts[:-1]), parts[-1]
    ctx.update({k: v for k, v in (given or {}).items() if v})
    return ctx


# ---------------------------------------------------------------- state facts the `when` of a note reads
def _git(root, *args):
    try:
        return subprocess.run(['git', '-C', root, *args], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def expected_state_key(ctx):
    """The backend key tfplan uses: <origin host/path>/.cloud/terraform/<layer>.tfstate."""
    url = _git(ctx['root'], 'remote', 'get-url', 'origin') if ctx.get('root') else ''
    m = re.match(r'(?:\w+@|https?://)([^:/]+)[:/](.+?)(?:\.git)?$', url)
    return f'{m.group(1)}/{m.group(2)}/.cloud/terraform/{ctx["layer"]}.tfstate' if m and ctx.get('layer') else None


def fact_state_key_wrong(ctx):
    """True when the terraform command runs (or would run) on another state than its layer's own key."""
    expected = expected_state_key(ctx)
    if not expected:
        return None
    for plain, words in segments(ctx['command']):
        if plain[:2] == ['terraform', 'init']:
            keys = [w.split('key=', 1)[1] for w in words if 'key=' in w]
            return keys[-1:] != [expected]
        if plain[0] == 'terraform' and len(plain) > 1 and plain[1] in ('plan', 'apply', 'show', 'state', 'output'):
            import json
            layer_dir = os.path.join(ctx['root'], '.cloud', 'terraform', ctx['layer'])
            try:
                with open(os.path.join(layer_dir, '.terraform', 'terraform.tfstate')) as f:
                    return json.load(f).get('backend', {}).get('config', {}).get('key') != expected
            except (OSError, ValueError):
                return True                       # never initialised: the plan would run on no state at all
    return None


def fact_tiktok_branch(ctx):
    return _git(ROOTS['tiktok'], 'rev-parse', '--abbrev-ref', 'HEAD') or None


def fact_proxy_mode(ctx):
    return any(w in ('--proxy', '--proxy-origin') for _, words in segments(ctx['command']) for w in words)


LOCAL = os.path.join(HERE, '.local')


def _json(path):
    import json
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def fact_tracer_stale(ctx):
    """True when the running Tracer started before the newest bundle was registered: it still serves the old one."""
    st = _json(os.path.join(LOCAL, 'trace.json'))
    try:
        os.kill(int(st['pid']), 0)
    except (TypeError, KeyError, ValueError, OSError):
        return False                              # no Tracer running
    bundles = ((_json(os.path.join(LOCAL, 'delivery-selection.json')) or {}).get('profiles') or {}).values()
    newest = max((os.path.getmtime(os.path.join(os.path.dirname(p), 'manifest.json')) for p in bundles
                  if os.path.exists(os.path.join(os.path.dirname(p), 'manifest.json'))), default=0)
    return newest > os.path.getmtime(os.path.join(LOCAL, 'trace.json'))


def fact_tracer_own_build(ctx):
    """True when the last matrix run judged a profile on the Tracer's own Stream Router build, not the deployed one."""
    import glob
    runs = sorted(glob.glob(os.path.join(LOCAL, 'matrix', 'run-*.json')))
    record = _json(runs[-1]) if runs else None
    if not record:
        return None
    return any('own build' in limit for r in record.get('revisions') or [] for limit in r.get('limits') or [])


def _layer_dir(ctx):
    return os.path.join(ctx['root'], '.cloud', 'terraform', ctx['layer']) if ctx.get('root') and ctx.get('layer') else None


def fact_workspace_unknown(ctx):
    d = _layer_dir(ctx)
    if not d or not ctx.get('workspace') or not os.path.isdir(os.path.join(d, 'vars')):
        return None
    return not os.path.exists(os.path.join(d, 'vars', ctx['workspace'] + '.tfvars'))


def fact_fastly_key_missing(ctx):
    return 'FASTLY_API_KEY' not in os.environ and 'FASTLY_API_KEY=' not in ctx['command']


def fact_edge_function_stale(ctx):
    """True when packages/edge-function/dist/edge-function.min.js is missing or older than its sources."""
    if not ctx.get('root'):
        return None
    pkg = os.path.join(ctx['root'], 'packages', 'edge-function')
    dist = os.path.join(pkg, 'dist', 'edge-function.min.js')
    if not os.path.isdir(pkg):
        return None
    if not os.path.exists(dist):
        return True
    built = os.path.getmtime(dist)
    return any(os.path.getmtime(os.path.join(d, f)) > built
               for d, _, files in os.walk(os.path.join(pkg, 'src')) for f in files)


FACTS = {'state_key_wrong': fact_state_key_wrong, 'tiktok_branch': fact_tiktok_branch, 'proxy_mode': fact_proxy_mode,
         'tracer_stale': fact_tracer_stale, 'tracer_own_build': fact_tracer_own_build,
         'workspace_unknown': fact_workspace_unknown, 'fastly_key_missing': fact_fastly_key_missing,
         'edge_function_stale': fact_edge_function_stale}
WHEN = re.compile(r'^(not\s+)?(\w+)(?:\s*(==|!=)\s*"([^"]*)")?$')


def holds(when, ctx):
    """`fact`, `not fact`, `fact == "v"` or `fact != "v"`. An unknown state (None) holds: better said than missed."""
    if not when:
        return True
    neg, name, op, value = WHEN.match(when.strip()).groups()
    got = FACTS[name](ctx)
    if got is None:
        return True
    ok = (got == value) if op == '==' else (got != value) if op == '!=' else bool(got)
    return ok != bool(neg)


# ---------------------------------------------------------------- selection
def patterns(note):
    return [p for p in note.get('for', []) if p != '*']


def covers(pattern, plain):
    """`terraform plan` covers `terraform -chdir=x plan -out=y`; a word may glob (`pnpm *manifest-rewriter*`)."""
    words = pattern.split()
    return len(plain) >= len(words) and all(fnmatch.fnmatchcase(w, p) for p, w in zip(words, plain))


def matches(note, ctx):
    plains = [p for p, _ in segments(ctx['command'])]
    if not any(covers(p, plain) for p in patterns(note) for plain in plains):
        return False
    for k, v in (note.get('scope') or {}).items():
        if ctx.get(k) and ctx[k] not in (v if isinstance(v, list) else [v]):
            return False
    return True


def applicable(command, cwd=None, kinds=None, given=None, notes=None, when_only=False):
    """The notes for that command line; when_only: only those a state triggered (the `notes` of a --json answer)."""
    ctx = context(command, cwd, given)
    return [n for n in (notes if notes is not None else load())
            if (not kinds or n['kind'] in kinds) and (n.get('when') or not when_only)
            and matches(n, ctx) and holds(n.get('when'), ctx)]


def global_musts(notes=None):
    return [n for n in (notes if notes is not None else load()) if n['kind'] == 'must' and '*' in n.get('for', [])]


def topic(pattern):
    words = pattern.split()
    return ' '.join(words[:2]) if words[0] == 'tiktok' and len(words) > 1 else words[0]


def index(notes=None):
    counts = {}
    for n in (notes if notes is not None else load()):
        for t in sorted({topic(p) for p in patterns(n)}):
            counts[t] = counts.get(t, 0) + 1
    return dict(sorted(counts.items()))


def compact(n):
    return {k: n[k] for k in ('id', 'kind', 'text', 'ref') if n.get(k)}


# ---------------------------------------------------------------- refs
def slug(heading):
    return re.sub(r'[^\w\- ]', '', heading.strip().lower()).replace(' ', '-')


def ref_exists(ref):
    """`repo:path#anchor`, the anchor a Markdown heading's GitHub slug."""
    repo, _, rest = ref.partition(':')
    path, _, anchor = rest.partition('#')
    full = os.path.join(ROOTS.get(repo, '/nonexistent'), path)
    if not os.path.isfile(full):
        return False
    if not anchor:
        return True
    with open(full) as f:
        return any(slug(line.lstrip('#')) == anchor for line in f if line.startswith('#'))
