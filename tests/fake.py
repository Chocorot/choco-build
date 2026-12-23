"""A small GitHub identity endpoint, ChocoHost site and node in one HTTP server, with faults that can be switched on."""
import hashlib
import json
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = 'abc123def456'
JOB_KEY = 'github-job-key'


class Fake:
    def __init__(self, build=None, env=None, **options):
        self.answer = {
            'deployment': 'dep000000001', 'maxBytes': 500 * 1024 * 1024, 'env': env or {},
            'build': {'run': 'static', 'rootDir': None, 'install': None, 'build': None, 'start': None, 'outputDir': None,
                      'nodeVersion': None, 'dockerfile': None, 'port': 3000, **(build or {})},
        }
        self.skip = options.get('skip')
        self.chunk = options.get('chunk', 1024 * 1024)
        self.health = options.get('health', 'live')     # what the version becomes after `finish`
        self.faults = dict(options.get('faults', {}))   # name -> how many times
        self.tokens, self.used, self.calls, self.finished, self.puts = 0, set(), [], [], []
        self.url = options.get('url', 'https://shop.example.test')
        self.extra = options.get('extra', {})           # more fields in the answer to `begin`
        self.asked, self.pictures = None, []
        self.wanted, self.part, self.release, self.state, self.error, self.tickets = None, b'', None, 'building', None, 0
        self.lock = threading.Lock()
        fake = self

        class Handler(_Handler):
            pass
        Handler.fake = fake
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.address = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def fault(self, name):
        """True as often as the fault was ordered."""
        with self.lock:
            left = self.faults.get(name, 0)
            self.faults[name] = max(0, left - 1)
            return left > 0


class _Handler(BaseHTTPRequestHandler):
    fake = None
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def reply(self, status, value, raw=None):
        body = raw if raw is not None else json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def hang_up(self):
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)

    def allowed(self):
        """Every token works once: a builder that reuses one is caught here."""
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        if not token.startswith('oidc-token-') or token in self.fake.used:
            self.reply(401, {'ok': False, 'error': 'bad token'})
            return False
        self.fake.used.add(token)
        return True

    def do_GET(self):
        fake, url = self.fake, urllib.parse.urlsplit(self.path)
        if url.path == '/oidc':
            query = urllib.parse.parse_qs(url.query)
            if self.headers.get('Authorization') != f'Bearer {JOB_KEY}' or query.get('audience') != [fake.address]:
                return self.reply(403, {})
            if fake.fault('oidc_down'):
                return self.reply(503, {})
            fake.tokens += 1
            return self.reply(200, {'value': f'oidc-token-{fake.tokens}'})
        if url.path == '/page':         # the live app itself, open to everybody
            return self.reply(200, None, b'<h1>hello</h1>')
        if not self.allowed():
            return None
        fake.calls.append(('GET', url.path))
        if fake.fault('poll_down'):
            return self.reply(502, None, b'<html>bad gateway</html>')
        if fake.finished and fake.state == 'starting' and not fake.fault('slow_start'):
            fake.state = fake.health
            fake.error = 'The app did not answer on port 3000' if fake.health == 'failed' else None
        return self.reply(200, {'state': fake.state, 'url': fake.url, 'error': fake.error})

    def do_POST(self):
        fake = self.fake
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if not self.allowed():
            return None
        fake.calls.append(('POST', self.path))
        if self.path == '/api/deploy/begin':
            if fake.fault('begin_down'):
                return self.reply(500, {})
            fake.asked = body
            if body.get('app') != APP:
                return self.reply(404, {})
            return self.reply(200, {'skip': True, 'reason': fake.skip} if fake.skip else {**fake.answer, **fake.extra})
        base = f"/api/deploy/{fake.answer['deployment']}"
        if self.path == base + '/picture':
            if fake.fault('picture_refused'):
                return self.reply(400, {'ok': False, 'error': 'Not a picture'})
            fake.pictures.append(body)
            return self.reply(200, {'ok': True})
        if self.path == base + '/upload':
            fake.wanted, fake.state, fake.tickets = body, 'uploading', fake.tickets + 1
            return self.reply(200, {'url': fake.address, 'ticket': f'ticket-{fake.tickets}', 'chunkBytes': fake.chunk})
        if self.path == base + '/finish':
            if fake.finished:
                return self.reply(404, {})
            fake.finished.append(body)
            fake.state = 'starting' if body['ok'] else 'failed'
            if fake.fault('finish_lost'):
                return self.hang_up()
            return self.reply(200, {'ok': True})
        return self.reply(404, {})

    def do_PUT(self):
        """The upload of the node, as in the contract. Wrong offsets are answered without reading the body, like the real one."""
        fake, url = self.fake, urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        length, offset, total = int(self.headers['Content-Length']), int(query['offset']), int(query['total'])
        fake.puts.append((offset, length))
        if url.path != '/api/transfer/release':
            return self.reply(404, {})
        if query['ticket'] != f'ticket-{fake.tickets}' or fake.fault('ticket_expired'):
            return self.reply(401, {'ok': False, 'error': 'Ticket expired'})
        if fake.fault('disk_full'):
            return self.reply(507, {'ok': False, 'error': 'Not enough free disk space on the node'})
        if offset and fake.fault('still_arriving'):     # it has not noticed yet that the connection of the piece before is dead
            return self.reply(409, {'ok': False, 'error': 'The piece before this one is still arriving', 'received': len(fake.part)})
        if offset and fake.fault('node_lost_it'):
            fake.part = b''
        if fake.release is not None:
            return self.reply(200, {'ok': True, 'done': True, 'received': total})
        if len(fake.part) != offset:
            return self.reply(409, {'ok': False, 'error': 'Chunk offset does not match', 'received': len(fake.part)})
        if fake.fault('drop_mid_chunk'):
            self.rfile.read(length // 2)
            return self.hang_up()
        data = self.rfile.read(length)
        fake.part += data
        if offset + length < total:
            if fake.fault('lost_answer'):
                return self.hang_up()
            return self.reply(200, {'ok': True, 'done': False, 'received': offset + length})
        if hashlib.sha256(fake.part).hexdigest() != fake.wanted['sha256'] or fake.fault('sha_mismatch'):
            fake.part = b''
            return self.reply(400, {'ok': False, 'error': 'The checksum does not match'})
        fake.release, fake.part = fake.part, b''
        if fake.fault('lost_last_answer'):
            return self.hang_up()
        return self.reply(200, {'ok': True, 'done': True, 'received': total})
