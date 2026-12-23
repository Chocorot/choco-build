"""The whole script against a small fake site and node: each step is a real process, as on GitHub."""
import base64
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import unittest

from helpers import SCRIPT, Case, Job, choco_build as cb
from fake import Fake

MEGABYTE = 1024 * 1024


class DeployTest(Case):
    def start(self, build=None, env=None, app=None, env_extra=None, **options):
        self.fake = Fake(build, env, **options)
        self.addCleanup(self.fake.close)
        return Job(self, self.fake, **({'app': app} if app else {}), extra=env_extra)

    def site(self, size=0):
        self.files({'index.html': '<h1>hello</h1>'})
        if size:
            with open(os.path.join(self.repo, 'big.bin'), 'wb') as f:
                f.write(os.urandom(size))

    def released(self):
        with tarfile.open(fileobj=io.BytesIO(self.fake.release), mode='r:gz') as archive:
            return {m.name: archive.extractfile(m).read() for m in archive.getmembers()}

    def assert_live(self, job):
        self.assertEqual(job.status, 'success', job.output)
        self.assertEqual(len(self.fake.finished), 1)
        self.assertTrue(self.fake.finished[0]['ok'])
        self.assertIn('https://shop.example.test', job.read('GITHUB_STEP_SUMMARY'))
        if os.path.exists(os.path.join(self.repo, 'big.bin')):
            with open(os.path.join(self.repo, 'big.bin'), 'rb') as f:
                self.assertEqual(self.released()['big.bin'], f.read())

    def assert_failed(self, job, reason, reported=True):
        self.assertEqual(job.status, 'failure', job.output)
        self.assertIn('::error title=ChocoHost::', job.output)
        self.assertIn(reason, job.output)
        self.assertIn('Not deployed', job.read('GITHUB_STEP_SUMMARY'))
        if reported:
            self.assertEqual([body['ok'] for body in self.fake.finished], [False])
            self.assertIn(reason, self.fake.finished[0]['error'])

    # --- the picture of a live web app
    def with_picture(self, chrome_script, size=0, **options):
        """A fake Chrome that writes what `chrome_script` says into the --screenshot file; the site's address is the fake server itself."""
        self.site()
        chrome = os.path.join(self.temp, 'chrome')
        with open(chrome, 'w', encoding='utf-8') as f:
            f.write(f'#!{sys.executable}\nimport os, sys, time\n'
                    "target = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--screenshot='))\n"
                    "scale = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--force-device-scale-factor='))\n"
                    f"open({os.path.join(self.temp, 'seen')!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n' + ' '.join(sorted(os.environ)) + '\\n')\n"
                    + chrome_script + '\n')
        os.chmod(chrome, 0o755)
        job = self.start(env_extra={'CHOCO_CHROME': chrome}, **options)
        self.fake.url = self.fake.address + '/page'
        return job

    def seen(self):
        with open(os.path.join(self.temp, 'seen'), encoding='utf-8') as f:
            return f.read()

    WEBP = "open(target, 'wb').write(b'RIFF0000WEBP' + b'x' * (300 * 1024 if scale == '0.75' else 100))"

    def test_a_picture_of_the_live_app(self):
        job = self.with_picture(self.WEBP, extra={'picture': True})
        self.assertEqual(job.run(), 'success', job.output)
        self.assertEqual(len(self.fake.pictures), 1)
        data = base64.b64decode(self.fake.pictures[0]['image'])
        self.assertEqual((data[:4], len(data)), (b'RIFF', 112))       # too big at first, smaller the second time
        seen = self.seen()
        for secret in ('ACTIONS_', 'CHOCO_', 'GITHUB_'):
            self.assertNotIn(secret, seen)
        self.assertNotIn('--no-sandbox', seen)
        self.assertEqual(self.fake.asked['features'], ['auto'])

    def test_no_picture_when_the_site_does_not_ask(self):
        job = self.with_picture(self.WEBP)
        self.assertEqual(job.run(), 'success', job.output)
        self.assertEqual(self.fake.pictures, [])
        self.assertFalse(os.path.exists(os.path.join(self.temp, 'seen')))

    def test_a_picture_never_fails_the_deploy(self):
        for script, options in (
            ('sys.exit(1)', {}),
            ("open(target, 'wb').write(b'not a picture')", {}),
            ("open(target, 'wb').write(b'RIFF0000WEBP' + b'x' * (300 * 1024))", {}),
            (self.WEBP, {'faults': {'picture_refused': 1}}),
        ):
            with self.subTest(script):
                job = self.with_picture(script, extra={'picture': True}, **options)
                self.assertEqual(job.run(), 'success', job.output)
                self.assertEqual(self.fake.pictures, [])
                self.assertEqual([body['ok'] for body in self.fake.finished], [True])
                self.assertNotIn('::error', job.output)
                shutil.rmtree(job.state)
                for name in job.files.values():
                    os.remove(name)

    # --- the good way
    def test_static_goes_live(self):
        self.site(3 * MEGABYTE)
        job = self.start(faults={'slow_start': 2})
        job.run()
        self.assert_live(job)
        self.assertEqual(self.released()['index.html'], b'<h1>hello</h1>')
        self.assertGreater(len(self.fake.puts), 3)
        self.assertNotIn('oidc-token', job.output)
        self.assertNotIn('ticket-', job.output)
        self.assertEqual(self.fake.tokens, len(self.fake.calls))    # a new identity for every single call

    def test_build_commands_and_values(self):
        self.files({'package.json': {'name': 'x'}, 'src.txt': 'built with '})
        secret = 'first line\nsecond "line" $(touch pwned)'
        job = self.start({'install': 'echo "installing $NODE_ENV."', 'build': 'mkdir -p dist && cat src.txt > dist/index.html && printf %s "$KEY" >> dist/index.html && echo "key: $KEY"'},
                         {'KEY': secret, 'NODE_ENV': 'production'})
        job.run()
        self.assert_live(job)
        self.assertEqual(self.released()['index.html'].decode(), 'built with ' + secret)
        self.assertIn('installing .', job.output)       # NODE_ENV is only there for the build itself
        shown = '\n'.join(line for line in job.output.splitlines() if not line.startswith('::add-mask::'))
        for text in (shown, self.fake.finished[0]['log']):
            self.assertIn('key: ***', text)
            self.assertNotIn('first line', text)
            self.assertNotIn('second', text)
        for line in ('first line', 'second "line" $(touch pwned)', 'first line%0Asecond "line" $(touch pwned)'):
            self.assertIn(f'::add-mask::{line}\n', job.output)
        self.assertFalse(os.path.exists(os.path.join(job.state, 'env.json')))
        self.assertFalse(os.path.exists(os.path.join(self.repo, 'pwned')))
        self.assertIn('cache-key<<', job.read('GITHUB_OUTPUT'))
        self.assertNotIn('choco-1-', job.read('GITHUB_OUTPUT'))     # no cache when there are values

    def test_skip_is_green(self):
        self.site()
        job = self.start(skip='The branch "test" is not deployed')
        self.assertEqual(job.run(), 'success')
        self.assertIn('::notice title=ChocoHost::Nothing to deploy: The branch "test" is not deployed', job.output)
        self.assertEqual([call for call in self.fake.calls], [('POST', '/api/deploy/begin')])
        self.assertEqual(job.read('GITHUB_OUTPUT'), '')

    def test_site_hiccups(self):
        self.site()
        job = self.start(faults={'begin_down': 2, 'oidc_down': 1, 'poll_down': 2})
        job.run()
        self.assert_live(job)

    # --- upload
    def test_connection_lost_in_the_middle_of_a_chunk(self):
        self.site(3 * MEGABYTE)
        job = self.start(faults={'drop_mid_chunk': 2, 'still_arriving': 3})
        job.run()
        self.assert_live(job)
        self.assertIn(1, [length for _offset, length in self.fake.puts])    # it asked with one byte

    def test_answer_lost_then_409_says_where_to_go_on(self):
        self.site(3 * MEGABYTE)
        job = self.start(faults={'lost_answer': 1})
        job.run()
        self.assert_live(job)
        self.assertIn('the node has 1.0 MB, going on from there', job.output)
        self.assertEqual(sum(offset == 0 and length > 1 for offset, length in self.fake.puts), 1)     # nothing was sent twice from the start

    def test_answer_to_the_last_chunk_lost(self):
        self.site(2 * MEGABYTE)
        job = self.start(faults={'lost_last_answer': 1})
        job.run()
        self.assert_live(job)

    def test_node_lost_the_file(self):
        self.site(3 * MEGABYTE)
        job = self.start(faults={'node_lost_it': 1})
        job.run()
        self.assert_live(job)
        job = self.start(faults={'node_lost_it': 99})
        job.state += '2'
        job.env['CHOCO_STATE'] = job.state
        self.assertEqual(job.run(), 'failure')
        self.assertIn('Upload gave up', job.output)

    def test_ticket_runs_out(self):
        self.site(2 * MEGABYTE)
        job = self.start(faults={'ticket_expired': 2})     # the first answer may be lost behind the chunk
        job.run()
        self.assert_live(job)
        self.assertGreaterEqual(self.fake.tickets, 2)

    def test_checksum_mismatch_once_and_always(self):
        self.site(2 * MEGABYTE)
        job = self.start(faults={'sha_mismatch': 1})
        job.run()
        self.assert_live(job)
        job = self.start(faults={'sha_mismatch': 99})
        job.env['CHOCO_STATE'] += '2'
        job.run()
        self.assert_failed(job, 'The checksum does not match')
        self.assertEqual(self.fake.faults['sha_mismatch'], 97)      # two tries, not more

    def test_full_disk_ends_at_once(self):
        self.site()
        job = self.start(faults={'disk_full': 99})
        job.run()
        self.assert_failed(job, 'Not enough free disk space')
        self.assertEqual(len(self.fake.puts), 1)

    # --- failures
    def test_failed_build_reports_the_end_of_the_log(self):
        self.files({'index.html': 'x'})
        job = self.start({'build': 'echo compiling; echo "type error in main.ts" >&2; exit 3'})
        job.run()
        self.assert_failed(job, 'The build command failed with exit code 3')
        self.assertIn('compiling\ntype error in main.ts\n', self.fake.finished[0]['log'])
        self.assertEqual(self.fake.puts, [])

    def test_failed_health_check(self):
        self.site()
        job = self.start(health='failed')
        job.run()
        self.assertEqual(job.status, 'failure')
        self.assertIn('::error title=ChocoHost::The app did not answer on port 3000', job.output)
        self.assertEqual([body['ok'] for body in self.fake.finished], [True])       # not reported a second time

    def test_replaced_by_a_newer_deployment(self):
        self.site()
        job = self.start(health='cancelled')
        job.run()
        self.assertEqual(job.status, 'failure')
        self.assertIn('This deployment was cancelled', job.output)

    def test_never_ready(self):
        self.site()
        job = self.start(health='starting')
        job.run()
        self.assertEqual(job.status, 'failure')
        self.assertIn('not ready within 5 minutes', job.output)

    def test_answer_to_finish_lost(self):
        self.site()
        job = self.start(faults={'finish_lost': 1})
        job.run()
        self.assert_live(job)

    def test_too_big(self):
        self.site(MEGABYTE)
        job = self.start()
        self.fake.answer['maxBytes'] = 1000
        job.run()
        self.assert_failed(job, 'are allowed')

    def test_bad_settings_are_reported(self):
        self.site()
        job = self.start({'rootDir': '../..'})
        job.run()
        self.assert_failed(job, 'outside the repository')

    def test_wrong_app_and_missing_permission(self):
        self.site()
        job = self.start(app='000000000000')
        job.run()
        self.assert_failed(job, 'Is this repository still connected', reported=False)
        self.assertEqual(self.fake.finished, [])
        job = self.start(env_extra={'ACTIONS_ID_TOKEN_REQUEST_TOKEN': ''})
        job.env['CHOCO_STATE'] += '2'
        job.run()
        self.assert_failed(job, 'id-token: write', reported=False)
        job = self.start(app='$(id)')
        job.env['CHOCO_STATE'] += '3'
        job.run()
        self.assert_failed(job, 'not an app id', reported=False)
        self.assertEqual(self.fake.calls, [])

    def test_cancelled_on_github(self):
        self.files({'index.html': 'x'})
        job = self.start({'build': 'echo started; sleep 60'})
        job.step('begin')
        process = subprocess.Popen([sys.executable, '-I', SCRIPT, 'build'], env=job.env, stdout=subprocess.PIPE, start_new_session=True)
        for line in process.stdout:
            if line == b'started\n':
                break
        os.killpg(process.pid, signal.SIGINT)
        begun = time.monotonic()
        self.assertEqual(process.wait(timeout=20), 130)
        process.stdout.close()
        self.assertLess(time.monotonic() - begun, 7)        # GitHub waits 7.5 seconds
        job.step('close', CHOCO_JOB_STATUS='cancelled')
        self.assertIn('cancelled on GitHub', self.fake.finished[0]['error'])
        self.assertIn('started', self.fake.finished[0]['log'])

    def test_node_version_that_does_not_exist(self):
        self.files({'package.json': {'scripts': {'build': 'x'}}})
        job = self.start({'nodeVersion': '99'})
        job.step('begin')
        self.assertIn('99', job.read('GITHUB_OUTPUT'))
        job.step('close', CHOCO_JOB_STATUS='failure', CHOCO_NODE_OUTCOME='failure')
        self.assertIn('Node 99 could not be installed', self.fake.finished[0]['error'])

    def test_no_redirects(self):
        self.assertIsNone(cb.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.test'))


class LineTest(Case):
    def test_state_file_is_private(self):
        state = cb.State(os.path.join(self.temp, 's'))
        state.write('env.json', {'A': 'b'})
        self.assertEqual(os.stat(state.path('env.json')).st_mode & 0o777, 0o600)
        self.assertEqual(json.dumps(state.take('env.json')), '{"A": "b"}')
        self.assertIsNone(state.read('env.json'))


if __name__ == '__main__':
    unittest.main()
