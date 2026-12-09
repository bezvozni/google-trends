"""Local Google Trends graph controls. No collection or Hub operations."""

import argparse
import json
import os
import threading
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from trends import paths
from trends.db import branch_policy as policy
from trends.db import query_store, schema
from trends.panel import branch_delete, branch_tree

STATIC = Path(__file__).resolve().parent / 'static'


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, database):
        self.database = Path(database)
        super().__init__(address, Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass

    def discard_small_body(self):
        """Avoid resetting a rejected local POST before its error reaches Windows clients."""
        try:
            size = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return
        if 0 < size <= 4096:
            previous = self.connection.gettimeout()
            try:
                self.connection.settimeout(5)
                self.rfile.read(size)
            except OSError:
                pass
            finally:
                self.connection.settimeout(previous)

    def respond(self, status, body, content_type='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header(
            'Content-Security-Policy',
            (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                "object-src 'none'; frame-ancestors 'none'"
            ),
        )
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        if self.headers.get('Host') != urlsplit(self.server.origin).netloc:
            if self.command == 'POST':
                self.discard_small_body()
            self.respond(403, dict(error='Недопустимый Host'))
            return False
        return True

    def do_GET(self):
        if not self.valid_host():
            return
        url = urlsplit(self.path)
        if url.path == '/api/health':
            self.respond(
                200,
                dict(service='google-trends-branches', pid=os.getpid(), database=str(self.server.database.resolve())),
            )
            return
        assets = {
            '/': ('branch_ui.html', 'text/html; charset=utf-8'),
            '/branch_ui.js': ('branch_ui.js', 'text/javascript; charset=utf-8'),
            '/branch_ancestors.js': ('branch_ancestors.js', 'text/javascript; charset=utf-8'),
            '/branch_tree.js': ('branch_tree.js', 'text/javascript; charset=utf-8'),
        }
        assets.update(
            {
                '/favicon.svg': ('branch_icon.svg', 'image/svg+xml'),
                '/favicon.ico': ('branch_icon.ico', 'image/vnd.microsoft.icon'),
            }
        )
        if url.path in assets:
            filename, mime = assets[url.path]
            self.respond(200, (STATIC / filename).read_bytes(), mime)
            return
        db = policy.open_db(self.server.database)
        try:
            args = parse_qs(url.query)

            def param(key, default=''):
                return args.get(key, [default])[0]

            with db:
                db.execute('BEGIN')
                if url.path == '/api/stats':
                    value = policy.stats(db)
                elif url.path == '/api/nodes':
                    offset = int(param('offset', '0'))
                    if offset < 0:
                        raise ValueError('offset must be positive')
                    value = policy.search(db, param('q')[:200], param('mode', 'all'), offset)
                elif url.path == '/api/node':
                    value = policy.node(db, param('term'))
                elif url.path == '/api/tree':
                    value = branch_tree.children(
                        db,
                        param('parent') if 'parent' in args else None,
                        param('focus') if 'focus' in args else None,
                        param('direction', 'children'),
                    )
                elif url.path == '/api/delete-plan':
                    value = branch_delete.plan(db, param('term'))
                elif url.path == '/api/delete-status':
                    value = branch_delete.status(db, str(uuid.UUID(param('request_id'))))
                else:
                    self.respond(404, dict(error='Не найдено'))
                    return
            self.respond(200, value)
        except KeyError:
            self.respond(404, dict(error='Узел не найден'))
        except ValueError:
            self.respond(400, dict(error='Некорректный запрос'))
        except Exception:
            self.respond(503, dict(error='База временно недоступна. Повторите запрос.'))
        finally:
            db.close()

    def do_POST(self):
        if not self.valid_host():
            return
        if self.path not in ('/api/policy', '/api/queries', '/api/delete', '/api/delete-cancel'):
            self.discard_small_body()
            self.respond(404, dict(error='Не найдено'))
            return
        if (
            self.headers.get('Origin') != self.server.origin
            or self.headers.get('Content-Type', '').split(';')[0] != 'application/json'
        ):
            self.discard_small_body()
            self.respond(403, dict(error='Изменение разрешено только из локального интерфейса'))
            return
        db = None
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096:
                raise ValueError()
            value = json.loads(self.rfile.read(size))
            if self.path in ('/api/delete', '/api/delete-cancel'):
                if not isinstance(value, dict):
                    raise ValueError()
                if not isinstance(value.get('request_id'), str):
                    raise ValueError()
                request_id = str(uuid.UUID(value['request_id']))
                db = policy.open_db(self.server.database)
                if self.path == '/api/delete-cancel':
                    committed = branch_delete.cancel(db, request_id)
                    self.respond(200, dict(cancelled=not committed, committed=committed))
                    return
                if not isinstance(value.get('term'), str) or not isinstance(value.get('fingerprint'), str):
                    raise ValueError()
                result = branch_delete.execute(db, value['term'], value['fingerprint'], request_id)
                self.respond(200, result)
                return
            if self.path == '/api/queries':
                terms = value.get('terms') if isinstance(value, dict) else None
                if not isinstance(terms, list) or not terms or not all(isinstance(term, str) for term in terms):
                    raise ValueError()
                normalized = list(dict.fromkeys(query_store.normalize_term(term) for term in terms))
                if None in normalized:
                    self.respond(400, dict(error='Каждый запрос должен содержать от 1 до 200 символов'))
                    return
                db = policy.open_db(self.server.database)
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    db.executemany(
                        'DELETE FROM setting WHERE key=?', [(branch_delete.PREFIX + term,) for term in normalized]
                    )
                    added = query_store.enqueue(db, normalized)
                    branch_delete.ensure_reference(db)
                self.respond(
                    201 if added else 200, dict(added=added, roots=normalized, existing=len(normalized) - len(added))
                )
                return
            if (
                not isinstance(value, dict)
                or not isinstance(value.get('term'), str)
                or len(value['term']) > 200
                or type(value.get('blocked')) is not bool
            ):
                raise ValueError()
            db = policy.open_db(self.server.database)
            with db:
                db.execute('BEGIN IMMEDIATE')
                if not policy.runtime(db)['ready']:
                    self.respond(
                        409, dict(error='Сборщик ещё не подтвердил поддержку политики. Изменение не сохранено.')
                    )
                    return
                policy.set_blocked(db, value['term'], value['blocked'])
            self.respond(200, policy.node(db, value['term']))
        except branch_delete.DeleteConflict as exc:
            self.respond(409, dict(error=str(exc)))
        except KeyError:
            self.respond(404, dict(error='Узел не найден'))
        except (ValueError, TypeError):
            self.respond(400, dict(error='Некорректное изменение'))
        except Exception:
            self.respond(503, dict(error='Изменение не подтверждено. Обновите узел перед повтором.'))
        finally:
            if db is not None:
                db.close()


def recover_deletion(database):
    with closing(policy.open_db(database)) as db:
        branch_delete.recover(db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--database', type=Path, default=paths.database())
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error('Existing queue database required')
    from trends.panel.branch_service import instance_lock

    with instance_lock(args.database.parent / 'branch-ui.lock'):
        backup = schema.prepare(args.database)
        server = Server(('127.0.0.1', args.port), args.database)
        threading.Thread(
            target=recover_deletion, args=(args.database,), daemon=True, name='recover-confirmed-deletion'
        ).start()
        print(server.origin, flush=True)
        if backup:
            print('Online backup: ' + str(backup), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


if __name__ == '__main__':
    main()
