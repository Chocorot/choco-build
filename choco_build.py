#!/usr/bin/env python3
"""Builds a repository on GitHub Actions and hands the result to a ChocoHost site.

One file, Python standard library only. `.github/workflows/deploy.yml` runs these steps in one job:

    begin    ask the site what to build, find out what the settings leave open
    build    run the build and pack the result into one file
    deliver  upload that file in chunks, start it, wait until it is live or failed
    close    always runs: tell the site when a step before it failed or was cancelled
    snap     after a live web app, if the site asks: one picture of its public address with the runner's Chrome
    picture  send that picture to the site. Neither of these two can fail the deploy

The steps share a folder (CHOCO_STATE). Everything else comes from the environment, never from shell text.
"""
import base64
import gzip
import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# --- pinned tools: change version and checksums together (docs/releasing.md) -------------------------------------
RAILPACK_VERSION = 'v0.46.1'
RAILPACK_SHA256 = {     # (system, machine) -> release file, checksum
    ('Linux', 'x86_64'): ('x86_64-unknown-linux-musl', '3430e5a918f53b8a55aa3a9ee7f8265c1438947ecc587bc7491397cf1d372a60'),
    ('Darwin', 'arm64'): ('arm64-apple-darwin', 'a2c816e5512aa2ba75e131ab7c70d4ab9b0380cfa18f8767429e832799b11bd6'),
}
RAILPACK_FRONTEND = f'ghcr.io/railwayapp/railpack-frontend:{RAILPACK_VERSION}@sha256:b496b103f716c43992c61bb525411f505942136811c336b30329421a038a59ef'
BUILDKIT_IMAGE = 'moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c'
PLATFORM = 'linux/amd64'

# --- limits ------------------------------------------------------------------------------------------------------
LOG_TAIL = 64 * 1024
CHUNK_MAX = 32 * 1024 * 1024
MASK_MIN = 4                    # shorter values ("1", "on") would blank out half of the log
CALL_TRIES = 5
PASSING = (0, 408, 425, 429)      # and every 5xx: worth another try
UPLOAD_TRIES = 8                # failures in a row without any new byte stored
PAUSE = float(os.environ.get('CHOCO_PAUSE', '1'))   # tests set it to 0: every wait is a multiple of this
POLL_EVERY, POLL_FOR = 5, 300
FEATURES = ['auto']             # what this builder understands, said at `begin` so the site does not send an old one something new
PICTURE_MAX = 200 * 1024
PICTURE_SCALES = ('0.75', '0.5')    # of a 1280x800 window: 960x600, and 640x400 when that is too big
PICTURE_SECONDS = 20            # for looking at the address and Chrome together; sending has its own 10
USER_AGENT = 'choco-build/1'    # Cloudflare refuses Python's default one


class BuildError(Exception):
    """A reason the user can read. It becomes the annotation, the summary and the site's error text.
    `unsure`: the call may have worked although no answer came. `passing`: the same call may work in a moment."""
    unsure = passing = False


# --- GitHub Actions output ---------------------------------------------------------------------------------------
def say(text=''):
    print(text, flush=True)

def _escape(text):
    return str(text).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')

def annotate(kind, text):
    say(f'::{kind} title=ChocoHost::{_escape(text)}')

def _append(variable, text):
    path = os.environ.get(variable)
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(text)

def set_outputs(values):
    for name, value in values.items():
        mark = secrets.token_hex(16)
        _append('GITHUB_OUTPUT', f'{name}<<{mark}\n{value}\n{mark}\n')

def summary(text):
    _append('GITHUB_STEP_SUMMARY', text + '\n')

def _plain(text):
    """Text from elsewhere, made harmless inside the Markdown summary."""
    return re.sub(r'([\\`*_\[\]<>&|#!])', r'\\\1', ' '.join(str(text).split()))


# --- secrets in logs ---------------------------------------------------------------------------------------------
def mask_words(values):
    """Everything that must not show up in a log: each value, each of its lines, and their usual escaped forms."""
    words = set()
    for value in values:
        for part in {value, *value.splitlines()}:
            for form in (part, part.strip(), json.dumps(part)[1:-1], urllib.parse.quote(part, safe='')):
                if len(form.strip()) >= MASK_MIN:
                    words.add(form)
    return sorted(words, key=lambda word: (-len(word), word))

def redact(text, words):
    for word in words:
        text = text.replace(word, '***')
    return text

_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


# --- state shared by the steps -----------------------------------------------------------------------------------
class State:
    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, mode=0o700, exist_ok=True)

    def path(self, name):
        return os.path.join(self.folder, name)

    def read(self, name, default=None):
        try:
            with open(self.path(name), encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    def write(self, name, value):
        fd = os.open(self.path(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f)

    def take(self, name, default=None):
        """Reads a file and removes it."""
        value = self.read(name, default)
        if os.path.exists(self.path(name)):
            os.remove(self.path(name))
        return value

    def log_tail(self):
        try:
            with open(self.path('build.log'), 'rb') as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - LOG_TAIL))
                data = f.read()
        except FileNotFoundError:
            return ''
        if size > LOG_TAIL:
            data = data.partition(b'\n')[2] or data
        return data.decode('utf-8', 'ignore')


# --- HTTP --------------------------------------------------------------------------------------------------------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None     # a token or a ticket never follows a redirect to another address

_opener = urllib.request.build_opener(NoRedirect)

def fetch(method, url, body=None, headers=None, timeout=60):
    """-> (status, object). status 0 = no answer (connection refused, lost, timed out)."""
    request = urllib.request.Request(url, data=body, method=method, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json', **(headers or {})})
    try:
        try:
            with _opener.open(request, timeout=timeout) as answer:
                status, raw = answer.status, answer.read(4 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            with e:
                status, raw = e.code, e.read(64 * 1024)
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        return 0, {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        # A page instead of an answer, e.g. from a proxy in between: with status 200 it is still no answer.
        return (0 if status < 300 else status), {}
    return status, value

def check_address(url, what):
    """An https origin (http only on this machine, for the tests)."""
    parts = urllib.parse.urlsplit(url if isinstance(url, str) else '')
    local = parts.scheme == 'http' and parts.hostname in ('127.0.0.1', 'localhost')
    if not (parts.scheme == 'https' or local) or not parts.hostname or parts.username or parts.query or parts.fragment or parts.path.strip('/'):
        raise BuildError(f'{what} is not a valid https address')
    return f'{parts.scheme}://{parts.netloc}'

def backoff(failures):
    time.sleep(PAUSE * min(30, 2 ** failures) * (0.75 + secrets.randbelow(500) / 1000))

def reason_of(status, value, what):
    if isinstance(value.get('error'), str) and value['error']:
        return f"{what}: {value['error']}"
    return f'{what}: ' + ('no answer' if status == 0 else f'answer {status}')

class Site:
    """The site's deploy API. Each call proves who we are with a new GitHub OIDC token."""
    timeout = 60
    token_timeout = 30

    def __init__(self, address):
        self.address = check_address(address, 'The input "site"')

    def _token(self):
        url, key = os.environ.get('ACTIONS_ID_TOKEN_REQUEST_URL'), os.environ.get('ACTIONS_ID_TOKEN_REQUEST_TOKEN')
        if not url or not key:
            raise BuildError('GitHub gave this job no identity. The workflow file in your repository needs "permissions: id-token: write".')
        url += ('&' if '?' in url else '?') + 'audience=' + urllib.parse.quote(self.address, safe='')
        status, value = fetch('GET', url, headers={'Authorization': f'Bearer {key}'}, timeout=self.token_timeout)
        token = value.get('value')
        return (200, token) if status == 200 and isinstance(token, str) and token else (status if status >= 400 else 0, None)

    def call(self, method, path, body=None, what='ChocoHost', tries=CALL_TRIES):
        unsure = False
        for failures in range(1, tries + 1):
            status, token = self._token()
            value, who = {}, 'GitHub identity'
            if token:
                who = what
                data = None if body is None else json.dumps(body).encode('utf-8')
                status, value = fetch(method, self.address + path, data, {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}, timeout=self.timeout)
                if 200 <= status < 300:
                    return value
                unsure = unsure or status == 0 or status >= 500
            passing = status in PASSING or status >= 500
            if not passing:
                break
            if failures < tries:
                backoff(failures)
        text = reason_of(status, value, who)
        if token and status in (401, 404) and not value.get('error'):
            text = f'{what}: refused. Is this repository still connected to the app, and is the app id in the workflow file right?'
        error = BuildError(text)
        error.unsure, error.passing = unsure, passing
        raise error


# --- finding out what the settings leave open --------------------------------------------------------------------
LOCK_FILES = (          # lock file -> package manager
    ('pnpm-lock.yaml', 'pnpm'), ('bun.lock', 'bun'), ('bun.lockb', 'bun'), ('yarn.lock', 'yarn'),
    ('package-lock.json', 'npm'), ('npm-shrinkwrap.json', 'npm'),
)
INSTALL = {             # package manager -> (with a lock file, without)
    'npm': ('npm ci', 'npm install'),
    'pnpm': ('pnpm install --frozen-lockfile', 'pnpm install --no-frozen-lockfile'),
    'yarn': ('yarn install --frozen-lockfile', 'yarn install'),
    'yarn-berry': ('yarn install --immutable', 'yarn install --no-immutable'),
    'bun': ('bun install --frozen-lockfile', 'bun install'),
}
PNPM_FOR_LOCK = (('5', '7'), ('6', '8'), ('9', '10'))      # lockfileVersion starts with -> pnpm version
TOOL_PACKAGE = {        # package manager -> (npm package, version when the repository names none); None = the one of Node
    'npm': ('npm', None), 'pnpm': ('pnpm', '10'), 'yarn': ('yarn', '1.22.22'), 'yarn-berry': ('@yarnpkg/cli-dist', '4'), 'bun': ('bun', '1'),
}
CACHE_VARIABLES = {     # package manager -> what tells it where to keep downloads
    'npm': ('npm_config_cache',), 'pnpm': ('npm_config_store_dir', 'pnpm_config_store_dir'), 'yarn': ('YARN_CACHE_FOLDER',),
    'yarn-berry': ('YARN_GLOBAL_FOLDER',), 'bun': ('BUN_INSTALL_CACHE_DIR',),
}
# Dependency -> framework. The first match wins, so what builds ON Vite stands above Vite.
# `folder` is read from the config file with `setting`; `hint` is said when no output folder shows up.
FRAMEWORKS = (
    {'name': 'Next.js', 'needs': 'next', 'config': 'next.config', 'setting': 'distDir', 'output': 'out', 'build': 'next build',
     'hint': 'Next.js only writes static files with `output: "export"` in next.config. Without it, choose the type "Server".'},
    {'name': 'Astro', 'needs': 'astro', 'config': 'astro.config', 'setting': 'outDir', 'output': 'dist', 'build': 'astro build',
     'hint': 'If this Astro site renders on a server, choose the type "Server".'},
    {'name': 'SvelteKit', 'needs': '@sveltejs/kit', 'config': 'svelte.config', 'setting': 'pages', 'output': 'build', 'build': 'vite build',
     'hint': 'SvelteKit only writes static files with @sveltejs/adapter-static. Without it, choose the type "Server".'},
    {'name': 'Create React App', 'needs': 'react-scripts', 'output': 'build', 'build': 'react-scripts build'},
    {'name': 'Gatsby', 'needs': 'gatsby', 'output': 'public', 'build': 'gatsby build'},
    {'name': 'Docusaurus', 'needs': '@docusaurus/core', 'output': 'build', 'build': 'docusaurus build'},
    {'name': 'Vue CLI', 'needs': '@vue/cli-service', 'config': 'vue.config', 'setting': 'outputDir', 'output': 'dist', 'build': 'vue-cli-service build'},
    {'name': 'Eleventy', 'needs': '@11ty/eleventy', 'output': '_site', 'build': 'eleventy'},
    {'name': 'Vite', 'needs': 'vite', 'config': 'vite.config', 'setting': 'outDir', 'output': 'dist', 'build': 'vite build'},
)
USUAL_OUTPUTS = ('dist', 'build', 'out', '_site', 'www', 'public')
CONFIG_ENDINGS = ('.js', '.ts', '.mjs', '.mts', '.cjs', '.cts')
NODE_DEFAULT = 'lts/*'
NODE_VERSION = re.compile(r'^[0-9A-Za-z.*/<>=^~| -]{1,64}$')
SETTINGS = ('run', 'rootDir', 'install', 'build', 'start', 'outputDir', 'nodeVersion', 'dockerfile')

def read_text(*parts, limit=1024 * 1024):
    try:
        with open(os.path.join(*parts), encoding='utf-8-sig', errors='replace') as f:
            return f.read(limit)
    except (OSError, ValueError):
        return ''

def read_package(folder):
    if not os.path.isfile(os.path.join(folder, 'package.json')):
        return None
    try:
        value = json.loads(read_text(folder, 'package.json'))
    except ValueError as e:
        raise BuildError(f'package.json cannot be read: {e}') from None
    if not isinstance(value, dict):
        raise BuildError('package.json is not an object')
    return value

def table(package, *names):
    """The named objects of a package.json, merged; anything of the wrong type is ignored."""
    merged = {}
    for name in names:
        value = (package or {}).get(name)
        if isinstance(value, dict):
            merged.update({k: v for k, v in value.items() if isinstance(v, str)})
    return merged

def inside(base, relative, what):
    """A path under `base`, also after following links."""
    full = os.path.realpath(os.path.join(base, relative))
    if '\0' in relative or os.path.isabs(relative) or not is_under(full, os.path.realpath(base)):
        raise BuildError(f'{what} "{relative}" is outside the repository')
    return full

def is_under(path, base):
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)

def clean_settings(build):
    if not isinstance(build, dict):
        raise BuildError('The site sent no build settings')
    settings = {}
    for name in SETTINGS:
        value = build.get(name)
        if value is not None and (not isinstance(value, str) or '\0' in value):
            raise BuildError(f'The setting "{name}" is not a text')
        settings[name] = (value or '').strip() or None
    if settings['run'] != 'auto' and settings['run'] not in RUNS:
        raise BuildError(f"Unknown app type \"{settings['run']}\"")
    return settings

def clean_env(env):
    if not isinstance(env, dict):
        raise BuildError('The site sent no valid build values')
    for name, value in env.items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,99}', name) or not isinstance(value, str) or '\0' in value:
            raise BuildError('The site sent an environment value that cannot be used')
    return env

def find_lock(folder, repo):
    """The nearest lock file from `folder` up to the top of the repository -> (folder, file name, manager)."""
    while True:
        for name, manager in LOCK_FILES:
            if os.path.isfile(os.path.join(folder, name)):
                return folder, name, manager
        if folder == repo or not is_under(folder, repo):
            return None
        folder = os.path.dirname(folder)

def package_manager(root, repo):
    """-> {name, version, folder, lock}. The packageManager field wins over the lock file, as in Railpack."""
    found = find_lock(root, repo)
    folder, lock, name = found or (root, None, 'npm')
    version = None
    for where in (root, folder):
        match = re.fullmatch(r'(npm|pnpm|yarn|bun)@(\d[0-9A-Za-z.-]*)(?:\+.*)?', str((read_package(where) or {}).get('packageManager', '')))
        if match:
            if match[1] != name:
                lock = next((file for file, manager in LOCK_FILES if manager == match[1] and os.path.isfile(os.path.join(folder, file))), None)
            name, version = match[1], match[2]
            break
    if name == 'pnpm' and lock and not version:
        match = re.search(r"^lockfileVersion:\s*'?\"?(\d+)", read_text(folder, lock, limit=4096), re.M)
        version = next((pnpm for start, pnpm in PNPM_FOR_LOCK if match and match[1] == start), None)
    if name == 'yarn':
        berry = not version.startswith(('0.', '1.')) if version else \
            os.path.isfile(os.path.join(folder, '.yarnrc.yml')) or bool(lock and '__metadata:' in read_text(folder, lock, limit=4096))
        name = 'yarn-berry' if berry else 'yarn'
    return {'name': name, 'version': version or TOOL_PACKAGE[name][1], 'folder': folder, 'lock': lock}

def node_version(folders):
    for folder in folders:
        for name in ('.nvmrc', '.node-version'):
            lines = [line.split('#')[0].strip() for line in read_text(folder, name, limit=4096).splitlines()]
            version = next((line for line in lines if line), None)
            if version:
                return version
        version = table(read_package(folder), 'engines').get('node', '').strip()
        if version:
            return version
    return None

def find_framework(package):
    needs = table(package, 'dependencies', 'devDependencies')
    return next((row for row in FRAMEWORKS if row['needs'] in needs), None)

def config_value(folder, row, setting):
    """A plain text value out of a JavaScript config file. It is only read, never run, so a computed value is not seen."""
    for ending in CONFIG_ENDINGS:
        text = read_text(folder, row.get('config', '') + ending)
        if row.get('config') and text:
            match = re.search(r'(?<![\w.])' + re.escape(setting) + r'''\s*:\s*(['"`])([^'"`$\n]+)\1''', text)
            return match[2] if match else None
    return None

def output_candidates(root, row):
    names = []
    if row:
        if row.get('setting'):
            value = config_value(root, row, row['setting'])
            if value:
                names += [os.path.join(config_value(root, row, 'root') or '', value), value]
        names.append(row['output'])
    names += USUAL_OUTPUTS
    return list(dict.fromkeys(os.path.normpath(name.lstrip('/')) for name in names))

def plan_node(settings, repo, root):
    """What both static and server need to know about a Node project."""
    package = read_package(root)
    manager = package_manager(root, repo) if package is not None else None
    version = settings['nodeVersion'] or node_version(dict.fromkeys([root, manager['folder'] if manager else root]))
    if version and not NODE_VERSION.match(version):
        raise BuildError('The Node version is not valid')
    return package, manager, version

def run_script(manager, script):
    return f"{manager['name'].split('-')[0]} run {script}"

def plan_static(settings, repo, root):
    package, manager, version = plan_node(settings, repo, root)
    row, scripts = find_framework(package), table(package, 'scripts')
    install, build, install_in = settings['install'], settings['build'], root
    if manager:
        if not install:
            install, install_in = INSTALL[manager['name']][0 if manager['lock'] else 1], manager['folder']
        if not build:
            build = run_script(manager, 'build') if 'build' in scripts else row and row['build']
    if package is not None and not build and not settings['install'] and not table(package, 'dependencies', 'devDependencies'):
        install = None          # plain HTML that only happens to have a package.json
    return {
        'framework': row['name'] if row else None, 'hint': row.get('hint') if row else None,
        'install': install, 'installIn': install_in, 'build': build, 'manager': manager,
        'node': (version or NODE_DEFAULT) if (package is not None or version) else None,
        'outputs': [settings['outputDir']] if settings['outputDir'] else output_candidates(root, row),
        'outputGiven': bool(settings['outputDir']),
    }

def plan_server(settings, repo, root):
    """Railpack finds out the rest. Only a package inside a bigger repository needs help: its lock file and the packages
    it uses are above it, so the whole repository goes in and the commands step into the folder."""
    package, manager, version = plan_node(settings, repo, root)
    context, commands = root, {name: settings[name] for name in ('install', 'build', 'start')}
    if manager and manager['folder'] != root:
        context, scripts = manager['folder'], table(package, 'scripts')
        for name in ('build', 'start'):
            if not commands[name] and name in scripts:
                commands[name] = run_script(manager, name)
        if not commands['start']:
            raise BuildError('No start command found. Add a "start" script to package.json, or set the start command in the app settings.')
        step = 'cd ' + shlex.quote(os.path.relpath(root, context)) + ' && '
        commands = {name: command and step + command for name, command in commands.items()}
        # Railpack looks at the top folder only.
        settings = {**settings, 'nodeVersion': version}
    return {**commands, 'context': context, 'node': None, 'railpackNode': settings['nodeVersion']}

def plan_docker(settings, repo, root):
    name = settings['dockerfile'] or 'Dockerfile'
    file = inside(repo, os.path.join(os.path.relpath(root, repo), name), 'The Dockerfile')
    if not os.path.isfile(file):
        raise BuildError(f'There is no "{name}" in the root folder of the app')
    return {'context': root, 'file': file, 'node': None}

# --- "auto": deciding how it runs -----------------------------------------------------------------------------------
NOT_NODE = (            # files that say "a program", whatever else is there
    'Procfile', 'requirements.txt', 'pyproject.toml', 'Pipfile', 'main.py', 'app.py', 'go.mod', 'Cargo.toml', 'Gemfile', 'composer.json',
    'index.php', 'pom.xml', 'build.gradle', 'build.gradle.kts', 'deno.json', 'deno.jsonc', 'mix.exs',
)
SERVER_PACKAGES = ('express', 'fastify', 'koa', 'hono', '@hono/node-server', '@nestjs/core', '@hapi/hapi', 'discord.js', 'socket.io')
BUNDLERS = ('parcel', 'webpack-cli')
RUNNERS = ('node', 'nodemon', 'tsx', 'ts-node', 'deno', 'pm2', 'pm2-runtime', 'python', 'python3', 'uvicorn', 'gunicorn', 'remix-serve', 'react-router-serve')
SERVE_COMMANDS = {'next': ('start',), 'nest': ('start',), 'nuxt': ('start', 'preview')}

def starts_server(scripts, name='start', depth=0):
    """Does this script run a program of the app? A dev server or a tool that only hands out files does not count."""
    for part in re.split(r'&&|\|\||;', scripts.get(name, '')):
        words = part.split()
        while words and (words[0] in ('cross-env', 'exec', '--', 'dotenv') or re.match(r'[A-Za-z_][A-Za-z0-9_]*=', words[0])):
            words.pop(0)
        if not words:
            continue
        first, rest = words[0], words[1:]
        if first in RUNNERS or (rest and rest[0] in SERVE_COMMANDS.get(first, ())):
            return True
        if first in ('npm', 'pnpm', 'yarn', 'bun') and rest:
            script = rest[1] if rest[0] == 'run' and len(rest) > 1 else rest[0]
            if script in scripts:
                if depth < 3 and starts_server(scripts, script, depth + 1):
                    return True
            elif first == 'bun' and re.search(r'\.[cm]?[jt]sx?$', script):
                return True
    return False

def detect_run(settings, root, worker=False):
    """-> (static, server or docker, why). Files are only read, never run."""
    there = lambda *parts: os.path.isfile(os.path.join(root, *parts))
    if settings['dockerfile'] or there('Dockerfile'):
        return 'docker', f"there is a {settings['dockerfile'] or 'Dockerfile'}"
    if worker:
        return 'server', 'a bot or worker is a program'
    if settings['start']:
        return 'server', 'a start command is set'
    if settings['outputDir']:
        return 'static', 'an output folder is set'
    package = read_package(root)
    if there('Procfile'):
        return 'server', 'there is a Procfile'
    if package is None:
        other = next((name for name in NOT_NODE if there(name)), None)
        if other:
            return 'server', f'there is a {other}'
        if any(there(folder, 'index.html') for folder in ('.', *USUAL_OUTPUTS)):
            return 'static', 'plain HTML'
        return 'server', 'no index.html found'
    row, needs = find_framework(package), table(package, 'dependencies', 'devDependencies')
    server = starts_server(table(package, 'scripts'))
    if row:
        name = row['name']
        if name == 'Next.js':
            # "next start" is in every new project, also in exported ones: only the export says it.
            static = config_value(root, row, 'output') == 'export'
        elif name == 'Astro':
            static = not server and '@astrojs/node' not in needs and config_value(root, row, 'output') not in ('server', 'hybrid')
        elif name == 'SvelteKit':
            static = '@sveltejs/adapter-static' in needs
        else:
            static = not server
        return ('static' if static else 'server'), f"{name}, {'only files' if static else 'it needs a server'}"
    if server:
        return 'server', 'the start script runs a program'
    library = next((name for name in SERVER_PACKAGES if name in table(package, 'dependencies')), None)
    if library:
        return 'server', f'it uses {library}'
    if there('index.html') or any(name in needs for name in BUNDLERS):
        return 'static', 'only files, no server program'
    return 'server', 'no static site found'

def make_plan(settings, repo, worker=False):
    repo = os.path.realpath(repo)
    root = inside(repo, (settings['rootDir'] or '.').lstrip('/') or '.', 'The root folder')
    if not os.path.isdir(root):
        raise BuildError(f"The root folder \"{settings['rootDir']}\" does not exist in this commit")
    run, why = settings['run'], None
    if run == 'auto':
        run, why = detect_run(settings, root, worker)
    return {'run': run, 'why': why, 'repo': repo, 'root': root, **RUNS[run]['plan'](settings, repo, root)}

def cache_keys(plan, app, commit):
    """Where the build may keep things between runs. See docs/how-it-works.md for why never with build values."""
    if plan['run'] == 'static':
        manager = plan['manager']
        if not manager or not manager['lock'] or not plan['install']:
            return '', ''
        with open(os.path.join(manager['folder'], manager['lock']), 'rb') as f:
            lock = hashlib.file_digest(f, 'sha256').hexdigest()
        prefix = f"choco-1-packages-{manager['name']}-"
        return prefix + lock[:32], prefix
    prefix = f"choco-1-image-{app}-{plan['run']}-"
    return f'{prefix}{commit}', prefix


# --- running commands --------------------------------------------------------------------------------------------
# What a build must not get: GitHub's identity and cache keys, our own inputs, and the files that steer later steps.
HIDDEN = re.compile(r'^(ACTIONS_|INPUT_|CHOCO_|GITHUB_TOKEN$|GITHUB_(ENV|PATH|OUTPUT|STATE|STEP_SUMMARY)$)')

def outside_env():
    return {name: value for name, value in os.environ.items() if not HIDDEN.match(name)}

class Runner:
    """Runs commands, shows their output, and keeps a copy without secrets and colours for the site."""
    def __init__(self, state, words=()):
        self.state, self.words = state, words

    def note(self, line):
        clean = _ANSI.sub('', redact(line.rstrip('\r\n').rsplit('\r', 1)[-1], self.words))
        with open(self.state.path('build.log'), 'a', encoding='utf-8') as f:
            f.write(clean + '\n')

    def tell(self, line):
        say(line)
        self.note(line)

    def run(self, argv, cwd=None, env=None, title=None):
        """-> exit code"""
        if title:
            say(f'::group::{_escape(title)}')
            self.note(f'== {title}')
        try:
            process = subprocess.Popen(argv, cwd=cwd, env=outside_env() if env is None else env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            raise BuildError(f'{os.path.basename(argv[0])} cannot be started: {e.strerror}') from None
        try:
            # A line without an end must not fill the memory, hence the limit.
            for raw in iter(lambda: process.stdout.readline(1024 * 1024), b''):
                line = redact(raw.decode('utf-8', 'replace'), self.words)
                sys.stdout.write(line)
                sys.stdout.flush()
                self.note(line)
            return process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
            process.stdout.close()
            if title:
                say('::endgroup::')

    def shell(self, command, cwd, env, title):
        """A command line the user wrote: it is a shell command by nature, and it is handed over as ONE argument."""
        code = self.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', command], cwd, env, f'{title}: {command}')
        if code:
            raise BuildError(redact(f'The {title.lower()} command failed with exit code {code}: {command}', self.words))


# --- packing -----------------------------------------------------------------------------------------------------
def digest(path):
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()

def _skip(name, plain):
    """Never published: git data and .env files. A site served straight from its repository also hides the rest of its workshop."""
    if name == '.git' or name == '.env' or name.startswith('.env.'):
        return True
    return plain and (name == 'node_modules' or (name.startswith('.') and name != '.well-known'))

def walk_files(folder, repo, plain=False):
    """Yields (name inside the archive, real path). Links are followed and stored as what they point at, but only
    inside the repository: the node takes no links, and nothing else of this machine may end up on a web site."""
    def visit(path, name, parents):
        real = os.path.realpath(path)
        if not is_under(real, repo):
            raise BuildError(f'"{name}" is a link to something outside the repository')
        if any(_skip(part, False) for part in os.path.relpath(real, repo).split(os.sep)):
            return
        mode = os.stat(real).st_mode if os.path.exists(real) else 0
        if stat.S_ISREG(mode):
            yield name, real
        elif stat.S_ISDIR(mode):
            if real in parents:
                raise BuildError(f'"{name}" is a link that leads back to itself')
            for child in sorted(os.listdir(real)):
                if not _skip(child, plain):
                    yield from visit(os.path.join(real, child), f'{name}/{child}' if name else child, parents | {real})
        elif os.path.islink(path):
            raise BuildError(f'"{name}" is a link to a file that does not exist')
    yield from visit(folder, '', frozenset())

def pack_folder(folder, repo, target, plain=False):
    """tar.gz of the folder's content; the same files always give the same archive. -> number of files"""
    count = 0
    with open(target, 'wb') as raw, gzip.GzipFile(filename='', fileobj=raw, mode='wb', compresslevel=6, mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode='w', format=tarfile.PAX_FORMAT) as archive:
        for name, path in walk_files(folder, repo, plain):
            info = tarfile.TarInfo(name)
            with open(path, 'rb') as f:
                info.size, info.mode = os.fstat(f.fileno()).st_size, 0o644
                archive.addfile(info, f)
            count += 1
    return count

def check_image(path):
    """The archive must hold exactly one image, for the node's processor."""
    with tarfile.open(path, 'r:') as archive:
        try:
            images = json.load(archive.extractfile('manifest.json'))
            config = json.load(archive.extractfile(images[0]['Config']))
        except (KeyError, IndexError, TypeError, ValueError):
            raise BuildError('The build gave no usable image') from None
    if len(images) != 1:
        raise BuildError('The build gave more than one image')
    found = f"{config.get('os')}/{config.get('architecture')}"
    if found != PLATFORM:
        raise BuildError(f'The image is for {found}, but ChocoHost runs {PLATFORM}. Remove a fixed --platform from the Dockerfile.')

def gzip_file(source, target):
    with open(source, 'rb') as f, open(target, 'wb') as raw, gzip.GzipFile(filename='', fileobj=raw, mode='wb', compresslevel=6, mtime=0) as packed:
        shutil.copyfileobj(f, packed, 1024 * 1024)
    os.remove(source)


# --- the three ways to build -------------------------------------------------------------------------------------
class Build:
    def __init__(self, state, plan, env, app, deployment, cache=None):
        self.state, self.plan, self.env, self.app, self.deployment, self.cache = state, plan, env, app, deployment, cache
        self.runner = Runner(state, mask_words(env.values()))

def install_tool(build, env):
    """Puts the package manager in the version the repository asks for in front of the PATH."""
    manager = build.plan['manager']
    if not manager or not manager['version']:
        return
    folder = build.state.path('tools')
    os.makedirs(folder, exist_ok=True)
    package = f"{TOOL_PACKAGE[manager['name']][0]}@{manager['version']}"
    # Run in our own folder, so that settings of the repository (.npmrc) have no say.
    code = build.runner.run(['npm', 'install', '--prefix', folder, '--no-audit', '--no-fund', '--loglevel=error', package], folder, outside_env(), f'Get {package}')
    # npm no longer runs a package's own install script. Only Bun needs it: it fetches the program.
    script = os.path.join(folder, 'node_modules', 'bun', 'install.js')
    if not code and os.path.isfile(script):
        code = build.runner.run(['node', script], os.path.dirname(script), outside_env())
    if code:
        raise BuildError(f'{package} could not be installed')
    env['PATH'] = os.path.join(folder, 'node_modules', '.bin') + os.pathsep + env['PATH']

def build_static(build):
    plan, runner = build.plan, build.runner
    env = outside_env()
    if build.cache:
        env.update({name: build.cache for name in CACHE_VARIABLES[plan['manager']['name']]})
    if plan['install'] or plan['build']:
        install_tool(build, env)
    bins = [os.path.join(folder, 'node_modules', '.bin') for folder in dict.fromkeys((plan['root'], plan['installIn']))]
    env['PATH'] = os.pathsep.join([*bins, env['PATH']])
    env.update(build.env)
    if plan['install']:
        # NODE_ENV=production would leave out the packages that do the build.
        runner.shell(plan['install'], plan['installIn'], {k: v for k, v in env.items() if k != 'NODE_ENV'}, 'Install')
    before = start_pages(plan)
    if plan['build']:
        runner.shell(plan['build'], plan['root'], env, 'Build')
    folder, plain = find_output(plan, before)
    if not os.path.isfile(os.path.join(folder, 'index.html')):
        annotate('warning', 'There is no index.html in the output folder, so the start page will be empty.')
    target = build.state.path('result')
    count = pack_folder(folder, plan['repo'], target, plain)
    if not count:
        raise BuildError('The output folder is empty')
    runner.tell(f"Packed {count} files from {os.path.relpath(folder, plan['repo'])}")
    return 'static', target

def start_pages(plan):
    """The index.html files where the output may be -> when they were written."""
    pages = {}
    for name in plan['outputs']:
        folder = os.path.realpath(os.path.join(plan['root'], name))
        page = os.path.join(folder, 'index.html')
        if is_under(folder, plan['repo']) and os.path.isfile(page):
            pages[folder] = os.stat(page).st_mtime_ns
    return pages

def find_output(plan, before):
    """-> (folder, plain). plain = the repository itself is the site. What the build did not write is not its output:
    `public/index.html` is a template in many projects."""
    root = plan['root']
    if plan['outputGiven']:
        name = plan['outputs'][0].lstrip('/') or '.'
        folder = inside(plan['repo'], os.path.join(os.path.relpath(root, plan['repo']), name), 'The output folder')
        if not os.path.isdir(folder):
            raise BuildError(f'The output folder "{name}" does not exist after the build')
        return folder, is_under(root, folder)
    if not plan['build'] and os.path.isfile(os.path.join(root, 'index.html')):
        return root, True
    for folder, written in start_pages(plan).items():
        if not plan['build'] or before.get(folder) != written:
            return folder, is_under(root, folder)
    text = 'No output folder with an index.html was found' + (' after the build.' if plan['build'] else '.')
    raise BuildError(f"{text} {plan['hint'] or 'Set the output folder in the app settings.'}")

def railpack_binary(state):
    system = (platform.system(), platform.machine())
    if system not in RAILPACK_SHA256:
        raise BuildError(f'Railpack is not set up for {system[0]} {system[1]}')
    name, checksum = RAILPACK_SHA256[system]
    folder = state.path('railpack')
    binary = os.path.join(folder, 'railpack')
    if os.path.isfile(binary):
        return binary
    os.makedirs(folder, exist_ok=True)
    archive = os.path.join(folder, 'railpack.tar.gz')
    url = f'https://github.com/railwayapp/railpack/releases/download/{RAILPACK_VERSION}/railpack-{RAILPACK_VERSION}-{name}.tar.gz'
    for failures in range(1, CALL_TRIES + 1):
        try:
            # GitHub answers with a redirect to its file store; the checksum decides, not the address.
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': USER_AGENT}), timeout=60) as answer, open(archive, 'wb') as f:
                shutil.copyfileobj(answer, f)
            break
        except OSError:
            if failures == CALL_TRIES:
                raise BuildError('Railpack could not be downloaded from GitHub') from None
            backoff(failures)
    if digest(archive) != checksum:
        raise BuildError('The downloaded Railpack does not have the expected checksum')
    with tarfile.open(archive) as f, open(binary, 'wb') as out:
        shutil.copyfileobj(f.extractfile('railpack'), out)
    os.chmod(binary, 0o755)
    return binary

def for_railpack(command):
    """Railpack 0.46 puts install and build commands between single quotes without looking at the quotes in them, which
    would tear `echo 'a b'` apart. The start command is not affected. test_builds.py notices when this changes."""
    return command and command.replace("'", "'\\''")

def build_server(build):
    plan, runner, state = build.plan, build.runner, build.state
    values = dict(build.env)
    for name, value in (('RAILPACK_INSTALL_CMD', for_railpack(plan['install'])), ('RAILPACK_NODE_VERSION', plan['railpackNode'])):
        if value:
            values[name] = value
    argv = [railpack_binary(state), 'prepare', '--plan-out', state.path('railpack-plan.json'), '--error-missing-start']
    for flag, value in (('--build-cmd', for_railpack(plan['build'])), ('--start-cmd', plan['start'])):
        if value:
            argv.append(f'{flag}={value}')
    argv += [f'--env={name}={value}' for name, value in values.items()]
    for failures in range(1, 4):
        code = runner.run([*argv, plan['context']], state.folder, None, 'Find out how to build it (Railpack)')
        if code != 75:          # 75 = worth another try, e.g. a download that failed
            break
        backoff(failures)
    if code:
        raise BuildError('Railpack does not know how to build or start this app. Set the build and start commands in the app settings; the log says what is missing.')
    shutil.rmtree(os.path.join(plan['context'], '.git'), ignore_errors=True)    # Railpack copies everything it sees into the image
    wanted = state.read('railpack-plan.json').get('secrets') or []
    given = {name: values[name] for name in wanted if name in values}
    # The hash makes a changed value build again. With values from the user it is salted, so it says nothing about them.
    salt = secrets.token_hex(16) if build.env else ''
    mark = hashlib.sha256(json.dumps([salt, sorted(given.items())]).encode('utf-8')).hexdigest()
    return build_image(build, state.path('railpack-plan.json'), given, [f'BUILDKIT_SYNTAX={RAILPACK_FRONTEND}', f'secrets-hash={mark}'])

def dockerfile_args(text):
    names = set()
    for line in re.sub(r'\\[ \t]*\r?\n', ' ', text).splitlines():
        match = re.match(r'\s*ARG\s+(.*)', line, re.I)
        if match:
            names.update(word.split('=')[0] for word in match[1].split())
    return names

def build_docker(build):
    declared = sorted(dockerfile_args(read_text(build.plan['file'])) & set(build.env))
    if declared:
        annotate('warning', f"The Dockerfile takes {', '.join(declared)} as ARG, so the value stays readable in the image. "
                            'Use "RUN --mount=type=secret,id=NAME,env=NAME" to keep it out.')
    return build_image(build, build.plan['file'], build.env, [f'{name}={build.env[name]}' for name in declared])

def build_image(build, file, values, build_args):
    """`values` are BuildKit secrets: there while a RUN command that asks for them runs, in no layer and no history."""
    state, runner = build.state, build.runner
    builder, folder, target = f'choco-build-{secrets.token_hex(4)}', state.path('secrets'), state.path('image.tar')
    argv = ['docker', 'buildx', 'build', '--builder', builder, '--platform', PLATFORM, '--progress', 'plain', '--provenance=false', '--sbom=false',
            '--file', file, '--tag', f'choco-build/{build.app}:{build.deployment}', '--output', f'type=docker,dest={target}']
    for arg in build_args:
        argv += ['--build-arg', arg]
    new_cache = None
    if build.cache:
        old_cache, new_cache = os.path.join(build.cache, 'layers'), os.path.join(build.cache, 'layers-new')
        if os.path.isfile(os.path.join(old_cache, 'index.json')):
            argv += ['--cache-from', f'type=local,src={old_cache}']
        argv += ['--cache-to', f'type=local,dest={new_cache},mode=max']
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        for name, value in values.items():
            with open(os.path.join(folder, name), 'w', encoding='utf-8', newline='') as f:
                f.write(value)
            argv += ['--secret', f'id={name},src={os.path.join(folder, name)}']
        code = runner.run(['docker', 'buildx', 'create', '--name', builder, '--driver', 'docker-container', '--driver-opt', f'image={BUILDKIT_IMAGE}', '--bootstrap'],
                          state.folder, None, 'Start BuildKit')
        if code:
            raise BuildError('BuildKit could not be started')
        code = runner.run([*argv, build.plan['context']], state.folder, None, 'Build the image')
        if code:
            raise BuildError(f'The image could not be built (exit code {code}). The log says which step failed.')
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        subprocess.run(['docker', 'buildx', 'rm', '--force', builder], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if new_cache and os.path.isdir(new_cache):
        shutil.rmtree(old_cache, ignore_errors=True)    # a fresh copy each time, or it would only ever grow
        os.rename(new_cache, old_cache)
    check_image(target)
    gzip_file(target, state.path('result'))
    return 'image', state.path('result')

RUNS = {
    'static': {'plan': plan_static, 'build': build_static},
    'server': {'plan': plan_server, 'build': build_server},
    'docker': {'plan': plan_docker, 'build': build_docker},
}


# --- upload ------------------------------------------------------------------------------------------------------
def megabytes(size):
    return f'{size / 1024 / 1024:.1f} MB'

def upload(site, deployment, path, form):
    total, sha256 = os.path.getsize(path), digest(path)

    def permit():
        answer = site.call('POST', f'/api/deploy/{deployment}/upload', {'format': form, 'sizeBytes': total, 'sha256': sha256}, 'Asking for an upload')
        chunk = answer.get('chunkBytes')
        if not isinstance(answer.get('ticket'), str):
            raise BuildError('Asking for an upload: the answer has no ticket')
        chunk = chunk if isinstance(chunk, int) and 0 < chunk <= CHUNK_MAX else CHUNK_MAX
        return check_address(answer.get('url'), 'The upload address'), answer['ticket'], chunk

    url, ticket, chunk = permit()
    offset = failures = rewinds = 0
    probe = refused = False
    say(f'Uploading {megabytes(total)}')
    with open(path, 'rb') as f:
        while True:
            f.seek(offset)
            # After a lost connection nobody knows what arrived. One byte asks: it is either the right next byte, or the
            # node answers 409 with what it has, and small enough that the answer is not lost behind 32 MB still being sent.
            data = f.read(1 if probe else chunk)
            query = urllib.parse.urlencode({'ticket': ticket, 'offset': offset, 'total': total})
            status, answer = fetch('PUT', f'{url}/api/transfer/release?{query}', data, {'Content-Type': 'application/octet-stream'}, timeout=300)
            received = answer.get('received')
            known = isinstance(received, int) and not isinstance(received, bool) and 0 <= received <= total
            # 409 with everything: the answer to the last chunk was lost.
            if (status == 200 and answer.get('done')) or (status == 409 and known and received == total):
                say('Upload complete')
                return
            probe = status == 0
            if status == 200 and known and received > offset:
                offset, failures = received, 0
                say(f'  {megabytes(received)} of {megabytes(total)}')
                continue
            if status == 409 and known and received != offset:
                rewinds += received < offset
                if rewinds <= 3:
                    say(f'  the node has {megabytes(received)}, going on from there')
                    offset = received
                    continue
            elif status == 400 and offset + len(data) == total and not (known and received == offset) and not refused:
                say('  the checksum did not match, sending the file once more')
                offset, refused = 0, True
                continue
            elif status in (401, 403):      # the ticket ran out
                url, ticket, chunk = permit()
            # 400 or 409 with our own offset: the piece did not arrive, or the node still waits for the dead connection before.
            elif not (status in PASSING or (status >= 500 and status != 507) or (status in (400, 409) and known)):
                raise BuildError(reason_of(status, answer, 'Upload'))
            failures += 1
            if failures >= UPLOAD_TRIES or rewinds > 3:
                raise BuildError(reason_of(status, answer, 'Upload gave up'))
            say(f'  interrupted at {megabytes(offset)}, trying again')
            backoff(failures)


# --- the four steps ----------------------------------------------------------------------------------------------
def web_address(value):
    return value if isinstance(value, str) and re.fullmatch(r'https?://[A-Za-z0-9.:/_-]{1,300}', value) else None

def step_begin(state, site):
    app = os.environ.get('CHOCO_APP', '')
    if not re.fullmatch(r'[a-z0-9]{12}', app):
        raise BuildError('The input "app" is not an app id')
    answer = site.call('POST', '/api/deploy/begin', {'app': app, 'features': FEATURES}, 'Starting the deployment')
    if answer.get('skip'):
        reason = answer.get('reason') if isinstance(answer.get('reason'), str) else 'this branch is not deployed'
        annotate('notice', f'Nothing to deploy: {reason}')
        summary(f'### Nothing to deploy\n\n{_plain(reason)}')
        return
    deployment = answer.get('deployment')
    if not isinstance(deployment, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', deployment):
        raise BuildError('Starting the deployment: the answer has no deployment')
    job = {'app': app, 'deployment': deployment, 'maxBytes': answer.get('maxBytes')}
    state.write('job.json', job)        # from here on `close` reports a failure
    env = clean_env(answer.get('env') or {})
    for word in mask_words(env.values()):
        say(f'::add-mask::{_escape(word)}')
    plan = make_plan(clean_settings(answer.get('build')), os.environ['CHOCO_REPO'], answer.get('kind') == 'worker')
    key, prefix = ('', '') if env else cache_keys(plan, app, os.environ.get('GITHUB_SHA', 'none'))
    picture = answer.get('picture') is True
    state.write('job.json', {**job, 'plan': plan, 'cache': bool(key), 'picture': picture})
    state.write('env.json', env)
    set_outputs({'go': 'true', 'node': plan['node'] or '', 'cache-key': key, 'cache-prefix': prefix, 'picture': 'true' if picture else ''})
    say(f"Deployment {deployment}, type {plan['run']}" + (f" (found out: {plan['why']})" if plan['why'] else ''))
    for name in ('framework', 'node', 'install', 'build', 'start'):
        if plan.get(name):
            say(f'  {name}: {plan[name]}')
    if env:
        say(f"  values for the build: {', '.join(sorted(env))}")

def step_build(state, _site):
    job, env = state.read('job.json'), state.take('env.json', {})
    cache = os.environ.get('CHOCO_CACHE') if job['cache'] else None
    build = Build(state, job['plan'], env, job['app'], job['deployment'], cache)
    form, path = RUNS[job['plan']['run']]['build'](build)
    size, most = os.path.getsize(path), job['maxBytes']
    build.runner.tell(f'Result: {megabytes(size)}')
    if isinstance(most, int) and size > most:
        raise BuildError(f'The result is {megabytes(size)}, but at most {megabytes(most)} are allowed')
    state.write('job.json', {**job, 'format': form})

def step_deliver(state, site):
    job = state.read('job.json')
    deployment = job['deployment']
    upload(site, deployment, state.path('result'), job['format'])
    state.write('job.json', {**job, 'finished': True})
    try:
        site.call('POST', f'/api/deploy/{deployment}/finish', {'ok': True, 'log': state.log_tail()}, 'Starting the new version')
    except BuildError as e:
        if not e.unsure:
            state.write('job.json', job)
            raise
        # An answer got lost: the state below tells the truth.
    say('Waiting for the new version to start')
    end = time.monotonic() + POLL_FOR * PAUSE
    while True:
        answer = {}
        try:
            answer = site.call('GET', f'/api/deploy/{deployment}', None, 'Waiting for the new version', tries=1)
        except BuildError as e:
            if not e.passing:
                raise
        address, now = web_address(answer.get('url')), answer.get('state')
        if now == 'live':
            state.write('job.json', {**job, 'finished': True, 'live': address})
            say(f'Live: {address}' if address else 'Live')
            annotate('notice', f'Live at {address}' if address else 'The new version is live')
            summary('### Live\n\n' + (f'<{address}>' if address else 'The new version runs.'))
            return
        if now in ('failed', 'cancelled'):
            reason = answer.get('error') if isinstance(answer.get('error'), str) and answer.get('error') else \
                'The new version did not start' if now == 'failed' else 'This deployment was cancelled'
            raise BuildError(reason)
        if time.monotonic() > end:
            raise BuildError('The new version was not ready within 5 minutes. The app page on ChocoHost shows how it goes on.')
        time.sleep(POLL_EVERY * PAUSE)

def step_close(state, site):
    job = state.read('job.json')
    if not job or job.get('finished'):
        return
    reason = state.read('error.json')
    if not reason:
        if os.environ.get('CHOCO_JOB_STATUS') == 'cancelled':
            reason = 'The build was cancelled on GitHub: by a newer push, by hand, or because it took too long'
        elif os.environ.get('CHOCO_NODE_OUTCOME') == 'failure':
            reason = f"Node {job.get('plan', {}).get('node')} could not be installed. Check the Node version."
        else:
            reason = 'The build stopped before it was done, maybe because it took too long. See the log on GitHub.'
        annotate('error', reason)
        summary(f'### Not deployed\n\n{_plain(reason)}')
    state.take('env.json')
    site.call('POST', f"/api/deploy/{job['deployment']}/finish", {'ok': False, 'error': reason[:2000], 'log': state.log_tail()}, 'Reporting the failure')
    state.write('job.json', {**job, 'finished': True})

# --- the picture of a live web app ---------------------------------------------------------------------------------
def image_kind(data):
    if data[:3] == b'\xff\xd8\xff':
        return 'jpeg'
    return 'webp' if data[:4] == b'RIFF' and data[8:12] == b'WEBP' else None

def answers(url, timeout):
    """Only a page that works is worth a picture. A redirect counts: Chrome follows it."""
    try:
        with _opener.open(urllib.request.Request(url, headers={'User-Agent': USER_AGENT}), timeout=timeout) as answer:
            return answer.status < 400
    except urllib.error.HTTPError as e:
        with e:
            return e.code < 400
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
        return False

def find_chrome():
    return os.environ.get('CHOCO_CHROME') or next(filter(None, map(shutil.which, ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser'))), None)

def screenshot(chrome, url, scale, folder, seconds):
    """-> the bytes of a webp, or None. The page is somebody's own code, so Chrome gets an empty environment (no token, no
    value), its own empty profile, and keeps its sandbox."""
    target = os.path.join(folder, f'{scale}.webp')
    env = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': folder, 'TMPDIR': folder, 'LANG': 'C.UTF-8'}
    argv = [chrome, '--headless=new', f'--user-data-dir={os.path.join(folder, "profile")}', '--no-first-run', '--no-default-browser-check',
            '--disable-extensions', '--disable-background-networking', '--disable-sync', '--mute-audio', '--hide-scrollbars',
            '--window-size=1280,800', f'--force-device-scale-factor={scale}', f'--timeout={int(seconds * 500)}', f'--screenshot={target}', url]
    process = subprocess.Popen(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        # Chrome may write the picture and only not leave: a file that stopped growing is done.
        end, size = time.monotonic() + seconds, 0
        while process.poll() is None and time.monotonic() < end:
            time.sleep(0.3)
            now = os.path.getsize(target) if os.path.exists(target) else 0
            if now and now == size:
                break
            size = now
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)      # with every process it started
        except OSError:
            pass
        process.wait()
    try:
        with open(target, 'rb') as f:
            return f.read(8 * 1024 * 1024)
    except OSError:
        return None

def step_snap(state, _site):
    job = state.read('job.json') or {}
    url, chrome = job.get('live'), find_chrome()
    if not job.get('picture') or not url:
        return
    end = time.monotonic() + PICTURE_SECONDS
    if not chrome:
        say('No picture: there is no Chrome on this runner')
        return
    if not answers(url, 5):
        say('No picture: the address did not answer with a page')
        return
    with tempfile.TemporaryDirectory(prefix='choco-picture-', ignore_cleanup_errors=True) as folder:
        for scale in PICTURE_SCALES:
            left = end - time.monotonic()
            if left < 2:
                break
            data = screenshot(chrome, url, scale, folder, min(left, 12))
            if data is None or image_kind(data) is None:
                break
            if len(data) <= PICTURE_MAX:
                with open(state.path('picture'), 'wb') as f:
                    f.write(data)
                say(f'Took a picture of the page ({len(data) // 1024} KB)')
                return
    say('No picture: Chrome gave none that could be used')

def step_picture(state, site):
    job = state.read('job.json') or {}
    if not os.path.isfile(state.path('picture')):
        return
    with open(state.path('picture'), 'rb') as f:
        data = f.read()
    os.remove(state.path('picture'))
    site.timeout = site.token_timeout = 5
    site.call('POST', f"/api/deploy/{job['deployment']}/picture", {'image': base64.b64encode(data).decode('ascii')}, 'Sending the picture', tries=1)
    say('ChocoHost has the picture')

STEPS = {'begin': step_begin, 'build': step_build, 'deliver': step_deliver, 'close': step_close, 'snap': step_snap, 'picture': step_picture}
EXTRAS = ('snap', 'picture')        # the app is live: nothing here may turn the check red

def main(argv):
    if len(argv) != 2 or argv[1] not in STEPS:
        say(f"usage: choco_build.py {'|'.join(STEPS)}")
        return 2
    state = State(os.environ['CHOCO_STATE'])
    try:
        STEPS[argv[1]](state, Site(os.environ.get('CHOCO_SITE', '')) if argv[1] not in ('build', 'snap') else None)
        return 0
    except Exception as e:
        if argv[1] in EXTRAS:
            say(f'No picture: {e if isinstance(e, BuildError) else type(e).__name__}')
            return 0
        if not isinstance(e, BuildError):
            raise
        annotate('error', e)
        if argv[1] != 'close':
            summary(f'### Not deployed\n\n{_plain(e)}')
            state.write('error.json', str(e))
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main(sys.argv))
