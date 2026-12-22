"""Real builds of the small projects in fixtures/. Slow, and they need the network and Docker, so only on request:

    CHOCO_REAL=1 python3 -m unittest discover -s tests -p 'test_builds.py'
"""
import gzip
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
import unittest
import urllib.request

from helpers import Case, Job
from fake import Fake

SECRET = 'build-token-7f3a91'


@unittest.skipUnless(os.environ.get('CHOCO_REAL'), 'set CHOCO_REAL=1 to run real builds')
class BuildTest(Case):
    def deploy(self, fixture, build, env=None, cache=None, state='state'):
        self.fixture(fixture) if fixture else None
        fake = Fake(build, env, chunk=8 * 1024 * 1024)
        self.addCleanup(fake.close)
        job = Job(self, fake, cache=cache, extra={'CHOCO_STATE': os.path.join(self.temp, state)})
        self.assertEqual(job.run(), 'success', job.output)
        self.output = job.output
        return fake.release

    def test_static_vite(self):
        cache = os.path.join(self.temp, 'cache')
        release = self.deploy('vite', {'run': 'static'}, cache=cache)
        with tarfile.open(fileobj=io.BytesIO(release), mode='r:gz') as archive:
            names = archive.getnames()
        self.assertIn('index.html', names)
        self.assertTrue(any(name.startswith('assets/') and name.endswith('.js') for name in names), names)
        self.assertTrue(os.listdir(cache))
        release = self.deploy('vite', {'run': 'static'}, {'VITE_GREETING': 'hello friend'}, state='state2')
        with tarfile.open(fileobj=io.BytesIO(release), mode='r:gz') as archive:
            script = next(archive.extractfile(m).read() for m in archive.getmembers() if m.name.endswith('.js'))
        self.assertIn(b'hello friend', script)

    def test_other_package_managers(self):
        for version in ('pnpm@10.34.10', 'yarn@1.22.22', 'yarn@4.19.0', 'bun@1.5.0'):
            with self.subTest(version):
                shutil.rmtree(self.repo)
                self.fixture('vite')
                os.remove(os.path.join(self.repo, 'package-lock.json'))
                with open(os.path.join(self.repo, 'package.json'), encoding='utf-8') as f:
                    package = json.load(f)
                self.files({'package.json': {**package, 'packageManager': version}})
                self.deploy(None, {'run': 'static'}, state='state-' + version)

    def image(self, release):
        """Loads the archive as the node does -> (name, everything in it as bytes)"""
        loaded = subprocess.run(['docker', 'load'], input=release, stdout=subprocess.PIPE, check=True).stdout.decode()
        name = loaded.split('Loaded image: ')[1].strip()
        self.addCleanup(subprocess.run, ['docker', 'image', 'rm', '--force', name], stdout=subprocess.DEVNULL, check=False)
        return name, gzip.decompress(release)

    def layers(self, raw):
        """All bytes of all layers: a value could hide in a compressed one."""
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
            for member in archive.getmembers():
                if member.isreg():
                    data = archive.extractfile(member).read()
                    yield gzip.decompress(data) if data[:2] == b'\x1f\x8b' else data

    def test_server_with_railpack(self):
        name, raw = self.image(self.deploy('server', {'run': 'server'}, {'BUILD_TOKEN': SECRET}))
        self.assertFalse(any(SECRET.encode() in data for data in self.layers(raw)), 'the value is in the image')
        self.assertNotIn(SECRET, '\n'.join(line for line in self.output.splitlines() if not line.startswith('::add-mask::')))
        box = subprocess.run(['docker', 'run', '--detach', '--rm', '--platform', 'linux/amd64', '--env', 'PORT=4123', '--publish', '127.0.0.1::4123', name],
                             stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        self.addCleanup(subprocess.run, ['docker', 'rm', '--force', box], stdout=subprocess.DEVNULL, check=False)
        port = subprocess.run(['docker', 'port', box, '4123'], stdout=subprocess.PIPE, check=True).stdout.decode().split(':')[-1].strip()
        for _ in range(60):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}', timeout=2) as answer:
                    said = json.load(answer)
                break
            except OSError:
                time.sleep(0.5)
        self.assertEqual(said, {'built': {'length': len(SECRET)}, 'ms': 1000, 'leaked': False})

    def test_server_inside_a_monorepo(self):
        """The app uses a package beside it, and the lock file is at the top."""
        self.files({'package.json': {'name': 'top', 'private': True, 'workspaces': ['apps/*', 'packages/*']},
                    'packages/words/package.json': {'name': 'words', 'version': '1.0.0', 'main': 'index.js'},
                    'packages/words/index.js': "module.exports = 'from the package beside'",
                    'apps/my api/package.json': {'name': 'api', 'version': '1.0.0', 'scripts': {'build': 'node -v > built.txt', 'start': 'node main.js'}, 'dependencies': {'words': '1.0.0'}},
                    'apps/my api/main.js': "console.log(require('words'), require('fs').readFileSync('built.txt', 'utf8'))",
                    'apps/my api/.nvmrc': '22'})
        subprocess.run(['npm', 'install', '--package-lock-only', '--no-audit', '--no-fund'], cwd=self.repo, stdout=subprocess.DEVNULL, check=True)
        name, _raw = self.image(self.deploy(None, {'run': 'server', 'rootDir': 'apps/my api'}))
        said = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/amd64', name], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertRegex(said, r'from the package beside v22\.')

    def test_server_uses_the_cache_and_the_settings(self):
        cache = os.path.join(self.temp, 'cache')
        settings = {'run': 'server', 'nodeVersion': '22', 'install': "npm ci && echo 'quoted  words'", 'build': 'node -v && node build.js'}
        self.deploy('server', settings, cache=cache)
        self.assertRegex(self.output, r'\bv22\.\d+')
        self.assertRegex(self.output, r'(?m)^#\d+ [\d.]+ quoted  words$')
        self.deploy('server', settings, cache=cache, state='state2')
        self.assertIn('CACHED', self.output)
        self.assertEqual(os.listdir(cache), ['layers'])

    def test_dockerfile(self):
        name, raw = self.image(self.deploy('docker', {'run': 'docker'}, {'BUILD_TOKEN': SECRET, 'PUBLIC_NAME': 'choco'}))
        self.assertFalse(any(SECRET.encode() in data for data in self.layers(raw)), 'the value is in the image')
        self.assertIn('takes PUBLIC_NAME as ARG', self.output)
        said = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/amd64', name], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertEqual(said, f'choco {len(SECRET)}\n')


if __name__ == '__main__':
    unittest.main()
