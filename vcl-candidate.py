#!/usr/bin/env python3
"""vcl-candidate.py — build the VCL a cdn-video change would deploy, without deploying it.

Takes the active VCL fetched by `tiktok refresh` and swaps in what a PR changes, the way Fastly
assembles a service version:

  --snippet NAME=FILE   replace the body of snippet NAME (between `# Snippet NAME : <prio>` and
                        `# Snippet NAME end`) with FILE, a cdn-video Terraform template
  --snippet NAME:TYPE:PRIO=FILE
                        place snippet NAME in vcl_TYPE at priority PRIO, the way Fastly orders a
                        service's snippets: for a snippet the change adds, or one it re-prioritises
  --table DICT.KEY=VAL  set one dictionary item; the table is declared if the VCL has none
  --var NAME=VALUE      a template variable: a comma list for `%{ for x in NAME ~}`, true/false
                        for `%{ if NAME ~}`; jwt_key_names defaults to the keys the active snippet
                        already reads from jwt_keys, protected_path to /out/v1/ (live)

Usage: vcl-candidate.py BASE.vcl OUT.vcl [--snippet NAME[:TYPE:PRIO]=FILE]... [--table D.K=V]...
                        [--var N=V]...
"""
import os
import re
import sys


def render(template, variables):
    """The slice of Terraform's templatefile the cdn-video snippets use."""
    def loop(m):
        name, items = m.group(1), variables.get(m.group(2))
        if items is None:
            sys.exit(f'template loops over {m.group(2)}: pass --var {m.group(2)}=a,b')
        return ''.join(m.group(3).replace('${' + name + '}', item) for item in items)

    out = re.sub(r'%\{ for (\w+) in (\w+) ~\}\n(.*?)%\{ endfor ~\}\n', loop, template, flags=re.S)

    def cond(m):
        value = variables.get(m.group(1))
        if value is None:
            sys.exit(f'template tests {m.group(1)}: pass --var {m.group(1)}=true|false')
        return m.group(2) if value is True or value == ['true'] else (m.group(4) or '')

    out = re.sub(r'%\{ if (\w+) ~\}\n(.*?)(%\{ else ~\}\n(.*?))?%\{ endif ~\}\n', cond, out, flags=re.S)
    for name, value in variables.items():
        if isinstance(value, list) and len(value) == 1:
            out = out.replace('${' + name + '}', value[0])
    leftover = re.search(r'%\{|\$\{\w+\}', out)
    if leftover:
        sys.exit(f'unrendered template syntax near: {out[leftover.start():leftover.start() + 40]!r}')
    return out


def replace_snippet(vcl, name, body):
    start = re.search(rf'^# Snippet {re.escape(name)} : \d+\n', vcl, re.M)
    end = vcl.find(f'# Snippet {name} end', start.end() if start else 0)
    if not start or end < 0:
        found = sorted(set(re.findall(r'^# Snippet (\S+) : \d+$', vcl, re.M)))
        sys.exit(f'no snippet {name} in the base VCL; it has: {", ".join(found)}')
    return vcl[:start.end()] + body.rstrip('\n') + '\n' + vcl[end:]


def place_snippet(vcl, name, kind, prio, body):
    """Put snippet NAME in vcl_KIND at PRIO: out of wherever it sits, then after every snippet of
    that subroutine whose priority is PRIO or lower, as Fastly orders them."""
    old = re.search(rf'^# Snippet {re.escape(name)} : \d+\n.*?^# Snippet {re.escape(name)} end\n\n*',
                    vcl, re.M | re.S)
    if old:
        vcl = vcl[:old.start()] + vcl[old.end():]
    # A subroutine runs to the next one: snippet bodies are not indented, so a `}` at column 0
    # does not mark its end
    sub = re.search(rf'^sub vcl_{re.escape(kind)} \{{\n', vcl, re.M)
    if not sub:
        sys.exit(f'--snippet {name}: the base VCL has no vcl_{kind}')
    nxt = re.compile(r'^sub ', re.M).search(vcl, sub.end())
    lo, hi = sub.end(), nxt.start() if nxt else len(vcl)
    starts = [m for m in re.compile(r'^# Snippet \S+ : (\d+)\n', re.M).finditer(vcl, lo, hi)]
    later = [m.start() for m in starts if int(m.group(1)) > prio]
    if later:
        at = later[0]
    else:   # after the subroutine's last snippet, else right after its #FASTLY macro
        ends = [m.end() for m in re.compile(r'^# Snippet \S+ end\n\n*', re.M).finditer(vcl, lo, hi)]
        macro = re.compile(rf'^\s*#FASTLY {re.escape(kind)}\n', re.M).search(vcl, lo, hi)
        at = ends[-1] if ends else macro.end() if macro else lo
    block = f'# Snippet {name} : {prio}\n{body.rstrip(chr(10))}\n# Snippet {name} end\n\n\n'
    return vcl[:at] + block + vcl[at:]


def table_anchor(vcl):
    """Where a new table declaration goes: before the first table, else before vcl_recv."""
    anchor = re.search(r'^table ', vcl, re.M) or re.search(r'^sub vcl_recv', vcl, re.M)
    if not anchor:
        sys.exit('the base VCL has neither a table nor a vcl_recv: is it a Fastly VCL?')
    return anchor.start()


def set_table_item(vcl, table, key, value):
    item = f'  "{key}": "{value}",\n'
    m = re.search(rf'^table {re.escape(table)} \{{\n(.*?)^\}}', vcl, re.M | re.S)
    if not m:   # a dictionary the change introduces: declare it next to the others
        at = table_anchor(vcl)
        return vcl[:at] + f'table {table} {{\n{item}}}\n\n' + vcl[at:]
    body = re.sub(rf'^\s*"{re.escape(key)}":.*\n', '', m.group(1), flags=re.M) + item
    return vcl[:m.start(1)] + body + vcl[m.end(1):]


def main(argv):
    if len(argv) < 2 or argv[0] in ('-h', '--help'):
        print(__doc__.strip()); return 0 if argv else 2
    base, out, rest = argv[0], argv[1], argv[2:]
    vcl = open(base).read()
    snippets, tables, variables = [], [], {}
    for flag, value in zip(rest[::2], rest[1::2]):
        if flag == '--snippet':
            snippets.append(value.split('=', 1))
        elif flag == '--table':
            ref, item_value = value.split('=', 1)
            tables.append((*ref.split('.', 1), item_value))
        elif flag == '--var':
            name, raw = value.split('=', 1)
            variables[name] = raw.split(',') if raw not in ('true', 'false') else raw == 'true'
        else:
            sys.exit(f'unknown option: {flag}')
    if len(rest) % 2:
        sys.exit(f'{rest[-1]} needs a value')

    # Same key names as the deployed snippet unless told otherwise: those are what jwt_keys holds.
    variables.setdefault('jwt_key_names', list(dict.fromkeys(
        re.findall(r'table\.lookup\(jwt_keys, "([^"]+)"', vcl))) or None)
    # jwt-recv's protected path prefix: the live one unless told otherwise (VoD: /<customer>/)
    variables.setdefault('protected_path', ['/out/v1/'])
    for ref, path in snippets:
        if not os.path.isfile(path):
            sys.exit(f'--snippet {ref}: no such file: {path}')
        body = render(open(path).read(), variables)
        name, _, placement = ref.partition(':')
        if placement:
            kind, _, prio = placement.partition(':')
            if not prio.isdigit():
                sys.exit(f'--snippet {ref}: expected NAME:TYPE:PRIO, e.g. recv-geoblock:recv:5')
            vcl = place_snippet(vcl, name, kind, int(prio), body)
        else:
            vcl = replace_snippet(vcl, name, body)
    # Fastly declares every dictionary of the service, items or not; a snippet may read one the
    # change introduces before anyone fills it.
    for table in dict.fromkeys(re.findall(r'table\.lookup\((\w+),', vcl)):
        if not re.search(rf'^table {table} \{{', vcl, re.M):
            at = table_anchor(vcl)
            vcl = vcl[:at] + f'table {table} {{\n}}\n\n' + vcl[at:]
    # Same for ACLs: Fastly declares them with the service, entries or not.
    for acl in dict.fromkeys(re.findall(r'client\.ip ~ (\w+)', vcl)):
        if not re.search(rf'^acl {acl} \{{', vcl, re.M):
            at = table_anchor(vcl)
            vcl = vcl[:at] + f'acl {acl} {{\n}}\n\n' + vcl[at:]
    for table, key, value in tables:
        vcl = set_table_item(vcl, table, key, value)
    with open(out, 'w') as f:
        f.write(vcl)
    print(out)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
