"""instrument.py — prepare a generated Fastly VCL so falco reports every stage.

The copy keeps the original line numbers, so a line falco reports is a line of the generated VCL:

- `# Snippet NAME : prio` becomes `# @process snippet:NAME`. falco records a request snapshot when
  it reaches the first statement after a `@process` comment, which gives one flow per snippet.
- `set req.hash += X;` also appends X to req.http.X-Tiktok-Hash, so the cache key falco built is
  readable afterwards (req.hash itself is not).
- every `return(deliver)` / `return(pass)` of vcl_fetch first copies beresp.ttl and the decision
  into req.http.X-Tiktok-TTL / X-Tiktok-Fetch: falco does not report the TTL an object would get,
  and the second-viewer replay needs it.
- with a stub port, every backend points at the local stub origin over plain HTTP, so what the
  middle would receive is recorded instead of being sent to staging.
- table overrides (the store panel) change, add or delete dictionary items in place.
"""
import re

SNIPPET_RE = re.compile(r'^# Snippet (\S+) : (\d+)$', re.M)
HASH_RE = re.compile(r'^(\s*)set req\.hash \+= (.+?);[ \t]*$', re.M)
BACKEND_RE = re.compile(r'^backend (\S+) \{\n(.*?)^\}', re.M | re.S)
FETCH_RETURN_RE = re.compile(r'\breturn\s*\(\s*(deliver|pass)\s*\)\s*;')
TABLE_RE = re.compile(r'^table (\w+)(?: \w+)? \{([^\n]*)\n(.*?)^\}', re.M | re.S)
ITEM_RE = re.compile(r'^(\s*)"((?:[^"\\]|\\.)*)"\s*:\s*(.*?),?\s*$')


def snippet_lines(vcl):
    """{snippet name: line number of its `# Snippet` marker} in the generated VCL."""
    return {m.group(1): vcl.count('\n', 0, m.start()) + 1 for m in SNIPPET_RE.finditer(vcl)}


def vcl_string(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def override_tables(vcl, overrides):
    """Apply {table: {key: value | None}} to the dictionaries declared in the VCL.

    A value replaces or adds the item, None deletes it. Line count is kept: a deleted item leaves
    an empty line and added items join the `table NAME {` line. Unknown tables are an error.
    """
    seen = set()

    def one(m):
        name, body = m.group(1), m.group(3)
        changes = overrides.get(name)
        if changes is None:
            return m.group(0)
        seen.add(name)
        pending = dict(changes)
        lines = []
        for line in body.split('\n'):
            item = ITEM_RE.match(line)
            if item and item.group(2) in pending:
                value = pending.pop(item.group(2))
                line = '' if value is None else f'{item.group(1)}{vcl_string(item.group(2))}: {vcl_string(value)},'
            lines.append(line)
        head = m.group(0).split('\n', 1)[0]
        added = ' '.join(f'{vcl_string(k)}: {vcl_string(v)},' for k, v in pending.items() if v is not None)
        return head + (' ' + added if added else '') + '\n' + '\n'.join(lines) + '}'

    out = TABLE_RE.sub(one, vcl)
    unknown = set(overrides) - seen
    if unknown:
        raise ValueError(f'no table {", ".join(sorted(unknown))} in the VCL')
    return out


def tables(vcl):
    """{table: {key: value}} as declared in the VCL (values unquoted)."""
    found = {}
    for m in TABLE_RE.finditer(vcl):
        items = {}
        for line in [m.group(2).strip()] + m.group(3).split('\n'):
            item = ITEM_RE.match(line)
            if item:
                value = item.group(3).strip()
                items[item.group(2)] = value[1:-1] if value.startswith('"') and value.endswith('"') else value
        found[m.group(1)] = items
    return found


def sub_span(vcl, name):
    """(start, end) of `sub NAME { ... }`, braces matched (snippets put `}` in column 0 too)."""
    m = re.search(rf'^sub {name} \{{', vcl, re.M)
    if not m:
        return None
    depth, i, n = 0, m.end() - 1, len(vcl)
    while i < n:
        c = vcl[i]
        if c == '#' or vcl.startswith('//', i):
            i = vcl.find('\n', i)
            i = n if i < 0 else i
        elif vcl.startswith('{"', i):
            i = vcl.find('"}', i + 2) + 1
        elif c == '"':
            i = vcl.find('"', i + 1)
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return m.start(), i + 1
        i += 1
    return None


def mark_fetch(vcl):
    """Copy beresp.ttl and the fetch decision into req headers right before vcl_fetch returns."""
    span = sub_span(vcl, 'vcl_fetch')
    if not span:
        return vcl
    inner = FETCH_RETURN_RE.sub(
        lambda r: (f'set req.http.X-Tiktok-TTL = beresp.ttl; set req.http.X-Tiktok-Fetch = "{r.group(1)}"; '
                   f'{r.group(0)}'), vcl[span[0]:span[1]])
    return vcl[:span[0]] + inner + vcl[span[1]:]


def instrument(vcl, stub_port=None, table_overrides=None):
    out = override_tables(vcl, table_overrides) if table_overrides else vcl
    out = SNIPPET_RE.sub(lambda m: f'# @process snippet:{m.group(1)}', out)
    out = HASH_RE.sub(lambda m: (f'{m.group(1)}set req.hash += {m.group(2)}; '
                                 f'set req.http.X-Tiktok-Hash = req.http.X-Tiktok-Hash "|" {m.group(2)};'), out)
    out = mark_fetch(out)
    if stub_port is not None:
        def to_stub(m):
            body = re.sub(r'^(\s*)\.host = "[^"]*";', r'\1.host = "127.0.0.1";', m.group(2), flags=re.M)
            body = re.sub(r'^(\s*)\.port = "[^"]*";', rf'\1.port = "{stub_port}";', body, flags=re.M)
            body = re.sub(r'^(\s*)\.ssl = true;', r'\1.ssl = false;', body, flags=re.M)
            return f'backend {m.group(1)} {{\n{body}}}'
        out = BACKEND_RE.sub(to_stub, out)
    if out.count('\n') != vcl.count('\n'):
        raise ValueError('instrumentation changed the line count; falco lines would no longer match')
    return out


def backends(vcl):
    """{backend name: host} as declared in the generated VCL."""
    found = {}
    for m in BACKEND_RE.finditer(vcl):
        host = re.search(r'^\s*\.host = "([^"]*)";', m.group(2), re.M)
        found[m.group(1)] = host.group(1) if host else None
    return found
