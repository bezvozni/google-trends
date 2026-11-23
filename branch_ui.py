"""Local Google Trends graph controls. No collection or Hub operations."""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import branch_policy as policy

ROOT = Path(__file__).resolve().parent


class Server(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, database):
        self.database = Path(database)
        super().__init__(address, Handler)
        self.origin = 'http://127.0.0.1:%d' % self.server_port


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, content_type='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        if self.headers.get('Host') != urlsplit(self.server.origin).netloc:
            self.respond(403, dict(error='Недопустимый Host'))
            return False
        return True

    def do_GET(self):
        if not self.valid_host(): return
        url = urlsplit(self.path)
        assets = {'/': ('branch_ui.html', 'text/html; charset=utf-8'),
                  '/branch_ui.js': ('branch_ui.js', 'text/javascript; charset=utf-8')}
        if url.path in assets:
            filename, mime = assets[url.path]
            self.respond(200, (ROOT/filename).read_bytes(), mime)
            return
        db = policy.open_db(self.server.database)
        try:
            args = parse_qs(url.query)
            def param(key, default=''): return args.get(key, [default])[0]
            with db:
                db.execute('BEGIN')
                if url.path == '/api/stats': value = policy.stats(db)
                elif url.path == '/api/nodes':
                    offset = int(param('offset', '0'))
                    if offset < 0: raise ValueError('offset must be positive')
                    value = policy.search(db, param('q')[:200], param('mode', 'all'), offset)
                elif url.path == '/api/node': value = policy.node(db, param('term'))
                else:
                    self.respond(404, dict(error='Не найдено')); return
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
        if not self.valid_host(): return
        if self.path != '/api/policy':
            self.respond(404, dict(error='Не найдено')); return
        if self.headers.get('Origin') != self.server.origin or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            self.respond(403, dict(error='Изменение разрешено только из локального интерфейса')); return
        db = None
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096: raise ValueError()
            value = json.loads(self.rfile.read(size))
            if not isinstance(value, dict) or not isinstance(value.get('term'), str) or len(value['term']) > 200 or type(value.get('blocked')) is not bool:
                raise ValueError()
            db = policy.open_db(self.server.database)
            if not policy.runtime(db)['ready']:
                self.respond(409, dict(error='Сборщик ещё не подтвердил поддержку политики. Изменение не сохранено.')); return
            policy.set_blocked(db, value['term'], value['blocked'])
            self.respond(200, policy.node(db, value['term']))
        except KeyError:
            self.respond(404, dict(error='Узел не найден'))
        except (ValueError, TypeError):
            self.respond(400, dict(error='Некорректное изменение'))
        except Exception:
            self.respond(503, dict(error='Изменение не подтверждено. Обновите узел перед повтором.'))
        finally:
            if db is not None: db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--database', type=Path, default=ROOT/'data/queue/trends.sqlite')
    args = parser.parse_args()
    if not args.database.is_file(): parser.error('Existing queue database required')
    backup = policy.prepare(args.database)
    server = Server(('127.0.0.1', args.port), args.database)
    print(server.origin, flush=True)
    if backup: print('Online backup: '+str(backup), flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()


if __name__ == '__main__': main()
