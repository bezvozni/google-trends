"""Optional, best-effort observation through the shared SDK. Never exports exceptions or URLs."""
import importlib.util
from pathlib import Path
import time

SDK = Path('<PC>/web_monitors/kit/track.py')
FIELDS = {'terms', 'geo', 'timeframe', 'transport', 'requested_provider', 'provider',
          'stage', 'duration_seconds', 'rows', 'complete_periods', 'cache_hit',
          'status', 'retry_after_seconds', 'retry_at', 'error', 'http_status'}


class Observation:
    def __init__(self, terms, timeframe, geo, transport, provider, endpoint=None, reporter=None):
        self.started = time.monotonic()
        self.values = dict(terms=list(terms), timeframe=timeframe, geo=geo or 'worldwide',
                           transport=transport, requested_provider=provider, provider=None, cache_hit=False)
        self.reporter = reporter
        self.wait = None
        self.terminal = False
        try:
            if self.reporter is None:
                spec = importlib.util.spec_from_file_location('trends_monitor_sdk', SDK)
                sdk = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(sdk)
                self.reporter = sdk.Reporter('google-trends', **({'endpoint': endpoint} if endpoint else {}))
            self.stage('start')
        except Exception:
            self.reporter = None

    def _call(self, method, *args, **kwargs):
        try:
            if self.reporter is not None:
                return getattr(self.reporter, method)(*args, worker='collector', **kwargs)
        except Exception:
            pass

    def _resume(self):
        if self.wait is not None:
            try:
                self.wait.__exit__(None, None, None)
            except Exception:
                pass
            self.wait = None

    def stage(self, name, waiting=False, **values):
        self._resume()
        self.values.update({k: v for k, v in values.items() if k in FIELDS})
        self.values.update(stage=name, duration_seconds=round(time.monotonic() - self.started, 3))
        self._call('step', name, **self.values)
        if waiting and self.reporter is not None:
            try:
                self.wait = self.reporter.waiting(name, worker='collector')
                self.wait.__enter__()
            except Exception:
                self.wait = None

    def finish(self, code, result):
        self._resume()
        self.terminal = True
        status = result.get('status', 'error')
        self.values.update(status=status, duration_seconds=round(time.monotonic() - self.started, 3),
                           cache_hit=status == 'cached')
        for key in ('rows', 'complete_periods', 'retry_after_seconds', 'error'):
            if key in result:
                self.values[key] = result[key]
        if result.get('retry_after_seconds') is not None:
            self.values['retry_at'] = time.time() + result['retry_after_seconds']
        route = result.get('transport')
        if isinstance(route, dict):
            self.values['provider'] = route.get('provider')
        if status in ('error', 'rate_limited'):
            self._call('failed', self.values.get('error', status), **self.values)
        else:
            self._call('done', **self.values)

    def close(self):
        self._resume()
        try:
            if self.reporter is not None:
                self.reporter.close(timeout=.2)
        except Exception:
            pass


def stage(observer, name, **values):
    """A broken observer cannot change the collection result or lease cleanup."""
    try:
        if observer is not None:
            observer.stage(name, **values)
    except Exception:
        pass
