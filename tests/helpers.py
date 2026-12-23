import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, 'choco_build.py')
sys.path[:0] = [ROOT, HERE]
sys.dont_write_bytecode = True

import choco_build  # noqa: E402
import fake as fake_module  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = os.path.realpath(tempfile.mkdtemp(prefix='choco-build-'))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.repo = os.path.join(self.temp, 'repo')
        os.mkdir(self.repo)

    def files(self, files, base=None):
        for name, content in files.items():
            path = os.path.join(base or self.repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content if isinstance(content, str) else json.dumps(content))

    def fixture(self, name):
        shutil.copytree(os.path.join(HERE, 'fixtures', name), self.repo, dirs_exist_ok=True)


class Job:
    """Runs the steps of deploy.yml in their order, each as its own process, with files where GitHub has them."""
    def __init__(self, case, fake, app=fake_module.APP, extra=None, cache=None):
        self.case, self.fake, self.output, self.status = case, fake, '', 'success'
        self.state = os.path.join(case.temp, 'state')
        self.files = {name: os.path.join(case.temp, name) for name in ('GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY')}
        self.env = {**os.environ, **self.files, 'CHOCO_PAUSE': '0.01', 'CHOCO_APP': app, 'CHOCO_SITE': fake.address + '/', 'CHOCO_REPO': case.repo,
                    'CHOCO_STATE': self.state, 'CHOCO_CACHE': cache or os.path.join(case.temp, 'cache'), 'GITHUB_SHA': 'c0ffee',
                    'ACTIONS_ID_TOKEN_REQUEST_URL': fake.address + '/oidc?api-version=2', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN': fake_module.JOB_KEY, **(extra or {})}

    def step(self, name, **env):
        done = subprocess.run([sys.executable, '-I', SCRIPT, name], env={**self.env, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1500, check=False)
        text = done.stdout.decode('utf-8', 'replace')
        self.output += text
        if os.environ.get('CHOCO_SHOW'):
            sys.stderr.write(text)
        if done.returncode:
            self.status = 'failure'
        return done.returncode

    def run(self):
        """-> 'success' or 'failure', like the check on GitHub"""
        if self.step('begin') == 0 and 'go<<' in self.read('GITHUB_OUTPUT'):
            if self.step('build') == 0:
                if self.step('deliver') == 0 and 'picture<<' in self.read('GITHUB_OUTPUT') and self.status == 'success':
                    self.step('snap', ACTIONS_ID_TOKEN_REQUEST_TOKEN='', ACTIONS_ID_TOKEN_REQUEST_URL='')
                    self.step('picture')
        self.step('close', CHOCO_JOB_STATUS=self.status)
        return self.status

    def read(self, name):
        try:
            with open(self.files[name], encoding='utf-8') as f:
                return f.read()
        except FileNotFoundError:
            return ''
