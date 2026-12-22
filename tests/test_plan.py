"""Finding out how to build a repository."""
import os
import unittest

from helpers import Case, choco_build as cb

NONE = dict.fromkeys(cb.SETTINGS)


class PlanTest(Case):
    def plan(self, run='static', **settings):
        return cb.make_plan(cb.clean_settings({**NONE, 'run': run, **settings}), self.repo)

    def refuses(self, text, run='static', **settings):
        with self.assertRaises(cb.BuildError) as caught:
            self.plan(run, **settings)
        self.assertIn(text, str(caught.exception))

    # --- package managers
    def test_package_managers(self):
        berry = '__metadata:\n  version: 8\n'
        for files, name, version, install in (
            ({}, 'npm', None, 'npm install'),
            ({'package-lock.json': '{}'}, 'npm', None, 'npm ci'),
            ({'pnpm-lock.yaml': "lockfileVersion: '9.0'\n"}, 'pnpm', '10', 'pnpm install --frozen-lockfile'),
            ({'pnpm-lock.yaml': "lockfileVersion: '6.0'\n"}, 'pnpm', '8', 'pnpm install --frozen-lockfile'),
            ({'pnpm-lock.yaml': 'lockfileVersion: 5.4\n'}, 'pnpm', '7', 'pnpm install --frozen-lockfile'),
            ({'yarn.lock': '# yarn lockfile v1\n'}, 'yarn', '1.22.22', 'yarn install --frozen-lockfile'),
            ({'yarn.lock': berry}, 'yarn-berry', '4', 'yarn install --immutable'),
            ({'bun.lock': '{}'}, 'bun', '1', 'bun install --frozen-lockfile'),
        ):
            with self.subTest(files):
                self.files({'package.json': {'scripts': {'build': 'x'}, 'dependencies': {'a': '1'}}, **files})
                plan = self.plan()
                self.assertEqual((plan['manager']['name'], plan['manager']['version'], plan['install']), (name, version, install))
                self.assertEqual(plan['build'], name.split('-')[0] + ' run build')
                for file in files:
                    os.remove(os.path.join(self.repo, file))

    def test_package_manager_field_wins(self):
        self.files({'package.json': {'packageManager': 'pnpm@9.1.2+sha512.abc', 'scripts': {'build': 'x'}}, 'package-lock.json': '{}'})
        plan = self.plan()
        self.assertEqual((plan['manager']['name'], plan['manager']['version']), ('pnpm', '9.1.2'))
        self.assertEqual(plan['install'], 'pnpm install --no-frozen-lockfile')      # its own lock file is not there
        self.files({'package.json': {'packageManager': 'yarn@4.5.0', 'scripts': {'build': 'x'}}, 'yarn.lock': ''})
        self.assertEqual(self.plan()['manager']['name'], 'yarn-berry')

    def test_a_strange_package_manager_field_is_ignored(self):
        self.files({'package.json': {'packageManager': 'npm@1 --prefix /; rm', 'scripts': {'build': 'x'}}})
        self.assertEqual(self.plan()['manager']['version'], None)

    # --- frameworks and output folders
    def test_frameworks(self):
        for needs, files, name, first in (
            ({'vite': '8'}, {}, 'Vite', 'dist'),
            ({'vite': '8'}, {'vite.config.ts': "export default { build: { outDir: 'site' } }"}, 'Vite', 'site'),
            ({'vite': '8'}, {'vite.config.js': "export default { root: 'src', build: { outDir: '../web' } }"}, 'Vite', 'web'),
            ({'next': '16'}, {'next.config.mjs': 'export default { output: "export" }'}, 'Next.js', 'out'),
            ({'next': '16'}, {'next.config.js': "module.exports = { output: 'export', distDir: 'web' }"}, 'Next.js', 'web'),
            ({'astro': '6', 'vite': '8'}, {}, 'Astro', 'dist'),
            ({'@sveltejs/kit': '3', 'vite': '8'}, {'svelte.config.js': "adapter({ pages: 'public_html' })"}, 'SvelteKit', 'public_html'),
            ({'@sveltejs/kit': '3', 'vite': '8'}, {}, 'SvelteKit', 'build'),
            ({'react-scripts': '5'}, {}, 'Create React App', 'build'),
        ):
            with self.subTest(name, files=files):
                self.files({'package.json': {'devDependencies': needs}, **files})
                plan = self.plan()
                self.assertEqual((plan['framework'], plan['outputs'][0]), (name, first))
                self.assertEqual(plan['build'], next(row['build'] for row in cb.FRAMEWORKS if row['name'] == name))
                for file in files:
                    os.remove(os.path.join(self.repo, file))

    def test_build_script_wins_over_the_framework(self):
        self.files({'package.json': {'scripts': {'build': 'tsc && vite build'}, 'devDependencies': {'vite': '8'}}})
        self.assertEqual(self.plan()['build'], 'npm run build')

    def test_plain_html(self):
        self.files({'index.html': 'hi'})
        plan = self.plan()
        self.assertEqual((plan['install'], plan['build'], plan['node']), (None, None, None))
        self.assertEqual(cb.find_output(plan, {}), (self.repo, True))
        self.files({'package.json': {'name': 'x'}})
        self.assertIsNone(self.plan()['install'])

    def test_settings_win(self):
        self.files({'package.json': {'scripts': {'build': 'x'}, 'devDependencies': {'vite': '8'}, 'engines': {'node': '20'}}, 'package-lock.json': '{}'})
        plan = self.plan(install='npm i --force', build='make', outputDir='web', nodeVersion='22')
        self.assertEqual((plan['install'], plan['build'], plan['outputs'], plan['node']), ('npm i --force', 'make', ['web'], '22'))
        self.assertEqual(self.plan(install='  ')['install'], 'npm ci')      # blank = not set

    def test_an_untouched_folder_is_not_the_output(self):
        self.files({'package.json': {'scripts': {'build': 'x'}, 'devDependencies': {'next': '16'}}, 'public/index.html': 'template'})
        plan = self.plan()
        before = cb.start_pages(plan)
        with self.assertRaises(cb.BuildError) as caught:
            cb.find_output(plan, before)
        self.assertIn('output: "export"', str(caught.exception))
        self.files({'out/index.html': 'built'})
        self.assertEqual(cb.find_output(plan, before), (os.path.join(self.repo, 'out'), False))

    # --- Node version
    def test_node_version(self):
        self.files({'package.json': {'scripts': {'build': 'x'}}})
        self.assertEqual(self.plan()['node'], 'lts/*')
        self.files({'package.json': {'scripts': {'build': 'x'}, 'engines': {'node': '>=20 <25'}}})
        self.assertEqual(self.plan()['node'], '>=20 <25')
        self.files({'.nvmrc': '# ours\nv22.1.0\n'})
        self.assertEqual(self.plan()['node'], 'v22.1.0')
        self.refuses('Node version', nodeVersion='22\nx=y')

    # --- monorepo
    def monorepo(self, **package):
        self.files({'package.json': {'workspaces': ['apps/*']}, 'package-lock.json': '{}', '.nvmrc': '22',
                    'apps/my web/package.json': {'scripts': {'build': 'vite build'}, 'devDependencies': {'vite': '8'}, **package}})

    def test_monorepo_static(self):
        self.monorepo()
        plan = self.plan(rootDir='apps/my web/')
        self.assertEqual((plan['install'], plan['installIn'], plan['root']), ('npm ci', self.repo, os.path.join(self.repo, 'apps/my web')))
        self.assertEqual(plan['node'], '22')
        self.assertEqual(self.plan(rootDir='apps/my web', install='make')['installIn'], plan['root'])

    def test_monorepo_server(self):
        self.monorepo(scripts={'build': 'b', 'start': 's'})
        plan = self.plan('server', rootDir='apps/my web')
        self.assertEqual((plan['context'], plan['build'], plan['start']), (self.repo, "cd 'apps/my web' && npm run build", "cd 'apps/my web' && npm run start"))
        self.assertEqual((plan['install'], plan['railpackNode']), (None, '22'))
        self.monorepo()
        self.refuses('start command', 'server', rootDir='apps/my web')

    def test_server_leaves_the_rest_to_railpack(self):
        self.files({'package.json': {'scripts': {'start': 'node .'}}, '.nvmrc': '20'})
        plan = self.plan('server')
        self.assertEqual([plan[name] for name in ('install', 'build', 'start', 'railpackNode', 'node')], [None] * 5)
        self.assertEqual(plan['context'], self.repo)

    # --- docker
    def test_docker(self):
        self.refuses('Dockerfile', 'docker')
        self.files({'api/docker/Dockerfile.prod': 'FROM x'})
        plan = self.plan('docker', rootDir='api', dockerfile='docker/Dockerfile.prod')
        self.assertEqual((plan['context'], plan['file']), (os.path.join(self.repo, 'api'), os.path.join(self.repo, 'api/docker/Dockerfile.prod')))

    def test_dockerfile_args(self):
        self.assertEqual(cb.dockerfile_args('ARG A\nFROM x\narg B=1 C\n# ARG D\nARG \\\n  E\nRUN echo ARG F'), {'A', 'B', 'C', 'E'})

    # --- refusals
    def test_paths_outside_the_repository(self):
        os.symlink(self.temp, os.path.join(self.repo, 'up'))
        for bad in ('..', 'a/../..', 'up', '../repo2'):
            self.refuses('outside the repository', rootDir=bad)
            self.refuses('outside the repository', 'docker', dockerfile=bad)
        self.refuses('does not exist', rootDir='nope')
        with self.assertRaises(cb.BuildError):
            cb.find_output(self.plan(outputDir='../x'), {})

    def test_bad_answers_of_the_site(self):
        for bad in (None, [], {}, {'run': 'mc'}, {'run': 'static', 'build': 5}, {'run': 'static', 'build': 'a\0b'}):
            with self.assertRaises(cb.BuildError):
                cb.clean_settings(bad)
        for bad in ([], {'A B': '1'}, {'A': 1}, {'A\n': '1'}, {'A': '\0'}, {'../x': '1'}):
            with self.assertRaises(cb.BuildError):
                cb.clean_env(bad)

    def test_broken_package_json(self):
        for bad in ('{', '[]'):
            self.files({'package.json': bad})
            self.refuses('package.json')
        self.files({'package.json': {'scripts': ['build'], 'dependencies': 'vite', 'engines': 'node'}})
        self.plan()

    # --- cache
    def test_cache_keys(self):
        self.files({'package.json': {'scripts': {'build': 'x'}, 'dependencies': {'a': '1'}}})
        self.assertEqual(cb.cache_keys(self.plan(), 'app', 'c1'), ('', ''))         # no lock file, nothing to go by
        self.files({'package-lock.json': '{}'})
        first = cb.cache_keys(self.plan(), 'app', 'c1')[0]
        self.assertEqual(first, cb.cache_keys(self.plan(), 'app', 'c2')[0])
        self.files({'package-lock.json': '{"a":1}'})
        self.assertNotEqual(first, cb.cache_keys(self.plan(), 'app', 'c1')[0])
        self.assertEqual(cb.cache_keys(self.plan('server'), 'app', 'c1'), ('choco-1-image-app-server-c1', 'choco-1-image-app-server-'))


if __name__ == '__main__':
    unittest.main()
