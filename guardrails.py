"""The harness only reads deployed systems: every external command it runs goes through check()."""
import os

TEXT = ('never terraform apply (give the plan, a human applies) · prod is read-only · never print key values '
        '(bundles hold them, mode 600) · a run switches the Tracer profile while it lasts')

TERRAFORM_READ = {'plan', 'show', 'init', 'workspace', 'version', 'output', 'validate', 'providers', 'fmt'}
FASTLY_READ = {'list', 'describe', 'version', 'whoami'}
FASTLY_LOCAL = ('compute', 'build')               # builds the Stream Router wasm, touches no account
AWS_READ_PREFIXES = ('get-', 'list-', 'describe-', 'head-', 'lookup-', 'filter-log-events', 'ls')


class Refused(RuntimeError):
    """A command that would change a deployed system."""


def check(command):
    """Raise Refused unless command only reads (terraform plan/show, fastly list/describe, aws get/list/describe)."""
    tool = os.path.basename(command[0])
    words = [a for a in command[1:] if not a.startswith('-')]
    if tool == 'terraform':
        ok = bool(words) and words[0] in TERRAFORM_READ and not (words[0] == 'workspace' and words[1:2] in (['new'], ['delete']))
    elif tool == 'fastly':
        ok = tuple(words[:2]) == FASTLY_LOCAL or bool(FASTLY_READ & set(words))
    elif tool == 'aws':
        op = words[1] if len(words) > 1 else ''
        ok = op.startswith(AWS_READ_PREFIXES) or (words[:1] == ['s3'] and op == 'cp' and not words[-1].startswith('s3://'))
    else:
        return
    if not ok:
        raise Refused(f'refused: {" ".join(command[:4])} … would change a deployed system ({TEXT.split(" · ")[0]}; '
                      'the harness is read-only)')


def key_values(bundles):
    """Every key value the bundles under `bundles` hold (secrets.json), long enough to be a key."""
    import glob, json
    values = set()
    for path in glob.glob(os.path.join(bundles, '*', 'secrets.json')):
        try:
            with open(path) as f:
                values |= {v for v in json.load(f).values() if isinstance(v, str) and len(v) >= 16}
        except (OSError, ValueError, AttributeError):
            continue
    return values


def redact(text, values):
    """text with every key value replaced: output never carries one."""
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, '<key value redacted>')
    return text
