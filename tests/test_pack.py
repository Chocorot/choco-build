"""Packing, hiding secrets, and small helpers."""
import io
import json
import os
import tarfile
import time
import unittest

from helpers import Case, choco_build as cb


class PackTest(Case):
    def pack(self, folder='', plain=False):
        target = os.path.join(self.temp, 'out.tar.gz')
        count = cb.pack_folder(os.path.join(self.repo, folder), self.repo, target, plain)
        with tarfile.open(target, 'r:gz') as archive:
            members = archive.getmembers()
            self.assertEqual(count, len(members))
            self.assertTrue(all(m.isreg() and m.uid == 0 and m.mode == 0o644 and not m.name.startswith(('/', '.git')) and '..' not in m.name for m in members))
            content = {m.name: archive.extractfile(m).read().decode() for m in members}
        with open(target, 'rb') as f:
            return content, f.read()

    def test_content_and_same_bytes_each_time(self):
        long = 'x' * 90 + '/' + 'ü' * 90 + '.js'
        self.files({'dist/index.html': 'a', 'dist/assets/app.js': 'b', f'dist/{long}': 'c', 'src/x.js': 'no'})
        first, raw = self.pack('dist')
        self.assertEqual(first, {'index.html': 'a', 'assets/app.js': 'b', long: 'c'})
        for name in ('index.html', 'assets/app.js'):
            os.utime(os.path.join(self.repo, 'dist', name), (time.time() + 99, time.time() + 99))
        self.assertEqual(self.pack('dist')[1], raw)

    def test_never_published(self):
        self.files({'d/index.html': 'a', 'd/.env': 's', 'd/.env.production': 's', 'd/sub/.git/config': 's', 'd/.well-known/x': 'ok', 'd/.htaccess': 'ok', 'd/node_modules/m.js': 'ok'})
        self.assertEqual(set(self.pack('d')[0]), {'index.html', '.well-known/x', '.htaccess', 'node_modules/m.js'})
        self.assertEqual(set(self.pack('d', plain=True)[0]), {'index.html', '.well-known/x'})

    def test_links(self):
        self.files({'dist/index.html': 'a', 'shared/logo.svg': 'logo', '.env': 'SECRET', '.git/config': 'x'})
        dist = os.path.join(self.repo, 'dist')
        os.symlink('../shared', os.path.join(dist, 'media'))
        os.symlink('../.env', os.path.join(dist, 'env.txt'))
        os.symlink('../.git', os.path.join(dist, 'history'))
        self.assertEqual(self.pack('dist')[0], {'index.html': 'a', 'media/logo.svg': 'logo'})
        for target, reason in (('/etc/hosts', 'outside'), ('../../..', 'outside'), ('.', 'back to itself'), ('gone', 'does not exist')):
            with self.subTest(target):
                link = os.path.join(dist, 'bad')
                os.symlink(target, link)
                with self.assertRaises(cb.BuildError) as caught:
                    self.pack('dist')
                self.assertIn(reason, str(caught.exception))
                os.remove(link)

    def image(self, images, config):
        path = os.path.join(self.temp, 'image.tar')
        with tarfile.open(path, 'w') as archive:
            for name, value in (('manifest.json', images), ('c.json', config)):
                raw = json.dumps(value).encode()
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
        return path

    def test_check_image(self):
        good = {'os': 'linux', 'architecture': 'amd64'}
        cb.check_image(self.image([{'Config': 'c.json'}], good))
        for images, config in (([{'Config': 'c.json'}], {**good, 'architecture': 'arm64'}), ([{'Config': 'c.json'}] * 2, good), ([], good), ([{'Config': 'x'}], good)):
            with self.assertRaises(cb.BuildError):
                cb.check_image(self.image(images, config))


class SecretTest(Case):
    def test_mask_words(self):
        words = cb.mask_words(['line one\nline "two"\r\n\nab', 'p@ss word', '1', 'true'])
        for word in ('line one', 'line "two"', 'line \\"two\\"', 'p@ss word', 'p%40ss%20word', 'true'):
            self.assertIn(word, words)
        self.assertFalse({'1', 'ab', ''} & set(words))
        self.assertEqual(cb.redact('see p@ss word and p%40ss%20word, line one', words), 'see *** and ***, ***')

    def test_log_has_no_secrets_and_no_colours(self):
        state = cb.State(os.path.join(self.temp, 's'))
        runner = cb.Runner(state, cb.mask_words(['topsecret\nsecond']))
        runner.note('\x1b[31mred topsecret\x1b[0m\x00 second\n')
        self.assertEqual(state.log_tail(), 'red *** ***\n')
        self.assertEqual(os.stat(state.folder).st_mode & 0o777, 0o700)

    def test_log_tail_is_limited(self):
        state = cb.State(os.path.join(self.temp, 's'))
        with open(state.path('build.log'), 'w', encoding='utf-8') as f:
            f.writelines(f'{i} ä\n' for i in range(50000))
        tail = state.log_tail()
        self.assertLessEqual(len(tail.encode()), cb.LOG_TAIL)
        self.assertTrue(tail.endswith('49999 ä\n'))
        self.assertRegex(tail.splitlines()[0], r'^\d+ ä$')

    def test_builds_do_not_see_github_keys(self):
        os.environ.update({'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'x', 'ACTIONS_RUNTIME_TOKEN': 'x', 'GITHUB_ENV': 'x', 'CHOCO_APP': 'x', 'GITHUB_REF_NAME': 'main'})
        self.addCleanup(lambda: [os.environ.pop(n, None) for n in ('ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ACTIONS_RUNTIME_TOKEN', 'GITHUB_ENV', 'CHOCO_APP', 'GITHUB_REF_NAME')])
        env = cb.outside_env()
        self.assertEqual(env['GITHUB_REF_NAME'], 'main')
        self.assertFalse([name for name in env if name.startswith(('ACTIONS_', 'CHOCO_')) or name == 'GITHUB_ENV'])

    def test_text_from_elsewhere_stays_text(self):
        self.assertEqual(cb._escape('a\n::error::b%'), 'a%0A::error::b%25')
        self.assertEqual(cb._plain('<img src=x>\n[a](b)'), '\\<img src=x\\> \\[a\\](b)')
        self.assertIsNone(cb.web_address('javascript:alert(1)'))
        self.assertIsNone(cb.web_address('https://x.test/)[evil](x'))

    def test_addresses(self):
        self.assertEqual(cb.check_address('https://a.test/', 'x'), 'https://a.test')
        for bad in ('http://a.test', 'ftp://a', 'https://u:p@a.test', 'https://a.test/x', 'https://a.test?x', '', None, 'https://'):
            with self.assertRaises(cb.BuildError):
                cb.check_address(bad, 'x')


if __name__ == '__main__':
    unittest.main()
