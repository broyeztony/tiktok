"""Long commands started from the Matrix screen: a matrix run, or a refresh of every deployed snapshot. One job at a
time, as a `tiktok` subprocess whose output goes to .local/jobs/<date>-<kind>.log; the screen polls its status."""
import os
import subprocess
import sys
import threading
import time

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
CLI = [sys.executable, os.path.join(HERE, 'cli.py')]
# the session aspects a run can take: the full plan (every base and its variants), or one setting on every base
ASPECTS = {'plan': None, 'deployed': 'pools=deployed', 'pools=protected': 'pools=protected',
           'pools=twins_unused': 'pools=twins_unused',
           'sr_revision=main': 'sr_revision=main'}


def commands(kind, options):
    """The tiktok commands of a job, validated: the screen chooses among fixed commands, never a free argv."""
    if kind == 'run':
        aspects = options.get('aspects', 'plan')
        if aspects not in ASPECTS:
            raise ValueError(f'aspects must be among {", ".join(ASPECTS)}')
        bases = [b for b in options.get('bases') or [] if isinstance(b, str)]
        from tiktok.matrix import engine
        unknown = set(bases) - set(engine.BASES)
        if unknown or len(bases) != len(options.get('bases') or []):
            raise ValueError(f'unknown bases: {", ".join(sorted(map(str, unknown))) or "not a list of ids"}')
        return [['matrix', 'run'] + (['--base=' + ','.join(bases)] if bases else [])
                + (['--aspects=' + ASPECTS[aspects]] if ASPECTS[aspects] else [])]
    if kind == 'refresh':
        # the inventory (and the catalogue from it) of both environments, then every bundle the matrix runs on
        return [['inventory', 'refresh', '--staging'], ['inventory', 'refresh', '--prod'], ['reconfig']]
    raise ValueError('kind must be run or refresh')


class Jobs:
    def __init__(self, local):
        self.directory = os.path.join(local, 'jobs')
        self.lock = threading.Lock()
        self.current = None

    def start(self, kind, options):
        steps = commands(kind, options)
        with self.lock:
            if self.current and self.current['state'] == 'running':
                raise ValueError(f'a {self.current["kind"]} job is running: wait for it')
            os.makedirs(self.directory, exist_ok=True)
            log = os.path.join(self.directory, time.strftime(f'%Y%m%d-%H%M%S-{kind}.log'))
            self.current = {'kind': kind, 'state': 'running', 'log': log, 'started': time.time(), 'exit': None,
                            'steps': [' '.join(['tiktok'] + s) for s in steps], 'step': 0}
            threading.Thread(target=self._run, args=(self.current, steps), daemon=True).start()
        return self.status()

    def _run(self, job, steps):
        code = 0
        with open(job['log'], 'w') as out:
            for i, step in enumerate(steps):
                job['step'] = i
                out.write(f'$ tiktok {" ".join(step)}\n')
                out.flush()
                code = subprocess.call(CLI + step, cwd=HERE, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                if code and job['kind'] == 'run':      # a run fails with 1 on any violation: still a finished run
                    code = 0 if code == 1 else code
                if code:
                    break
        job.update(state='done' if code == 0 else 'failed', exit=code, ended=time.time())

    def status(self, lines=40):
        job = dict(self.current or {})
        if job.get('log') and os.path.exists(job['log']):
            with open(job['log'], errors='replace', newline='') as f:
                # the run's progress line rewrites itself with \r: keep its last state
                job['tail'] = [line.rsplit('\r', 1)[-1] for line in f.read().split('\n')[-lines:]]
        job.pop('log', None)
        return {'job': job or None}
