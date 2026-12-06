"""Bounded, cached Google Trends collection; no background scheduling."""
import earnings_path  # Make the public workspace package available to standalone runs.
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from contextlib import nullcontext
from telemetry import stage

ROOT = Path(__file__).resolve().parent


def save_json(path, value):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def collect(terms, timeframe, geo, output, fetch=None, now=None, provider='auto', transport='hub', observer=None):
    try:
        code, result = _collect(terms, timeframe, geo, output, fetch, now, provider, transport, observer)
    except BaseException as exc:
        if observer is not None:
            try:
                observer.finish(1, {'status': 'error', 'error': type(exc).__name__})
            except Exception:
                pass
        raise
    if observer is not None:
        try:
            observer.finish(code, result)
        except Exception:
            pass
    return code, result


def _collect(terms, timeframe, geo, output, fetch=None, now=None, provider='auto', transport='hub', observer=None):
    stage(observer, 'cache')
    now = time.time() if now is None else now
    output.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps([terms, timeframe, geo, transport, provider]).encode()).hexdigest()[:16]
    result_path = output / (key + '.json')
    state_path = output / 'state.json'
    lock = output / '.lock'
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return 3, {'status': 'busy', 'message': 'Another collection owns the output lock.'}
    try:
        os.close(fd)
        if result_path.exists():
            cached = json.loads(result_path.read_text(encoding='utf-8'))
            if now - cached['fetched_at'] < 21600:
                stage(observer, 'cache_hit', cache_hit=True)
                return 0, {**cached, 'status': 'cached', 'file': str(result_path)}
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
        if state.get('next_request_at', 0) > now:
            stage(observer, 'cooldown', waiting=True)
            return 2, {'status': 'cooldown', 'retry_after_seconds': int(state['next_request_at'] - now) + 1}
        save_json(state_path, {'next_request_at': now + 60})
        try:
            df = fetch(terms, timeframe, geo) if fetch else fetch_google(terms, timeframe, geo, provider=provider, transport=transport, observer=observer)
            if df is None or df.empty or any(term not in df for term in terms):
                raise ValueError('Google returned no usable time series')
            full = df
            if 'isPartial' in df:
                partial = df['isPartial'].astype(str).str.lower().isin(['true', '1'])
                full = df.loc[~partial]
            if full.empty:
                raise ValueError('No complete periods in response')
            stage(observer, 'save', rows=len(df), complete_periods=len(full))
            csv_path = output / (key + '.csv')
            temp = csv_path.with_suffix('.csv.tmp')
            df.to_csv(temp)
            os.replace(temp, csv_path)
            result = {'status': 'ok', 'fetched_at': now, 'terms': terms,
                      'timeframe': timeframe, 'geo': geo or 'worldwide',
                      'rows': len(df), 'complete_periods': len(full),
                      'means': full[terms].mean().round(3).to_dict(), 'csv': str(csv_path)}
            if not fetch:
                result['transport'] = df.attrs.get('transport')
            save_json(result_path, result)
            return 0, {**result, 'file': str(result_path)}
        except Exception as exc:
            response = getattr(exc, 'response', None)
            limited = response is not None and response.status_code == 429
            delay = 300 if limited else 60
            if limited:
                try:
                    delay = max(delay, int(response.headers.get('Retry-After', '0')))
                except ValueError:
                    pass
            failure = {'status': 'rate_limited' if limited else 'error',
                       'error': type(exc).__name__, 'message': str(exc)[:1000],
                       'failed_at': now, 'retry_after_seconds': delay}
            save_json(state_path, {'next_request_at': time.time() + delay})
            save_json(output / 'last-error.json', failure)
            return 2 if limited else 1, failure
    finally:
        lock.unlink()


def fetch_google(terms, timeframe, geo, provider='auto', transport='hub', observer=None):
    from curl_cffi import requests
    from trends_api import fetch_timeline
    from session_provider import VPNHubClient

    if transport not in ('hub', 'direct'):
        raise ValueError('Unknown transport')

    # One local lease owns all requests/cookies in this operation. Never fall back
    # to the machine's connection or export the credential-bearing proxy URL.
    if transport == 'hub':
        stage(observer, 'lease', waiting=True)
    context = (VPNHubClient().session(provider=provider, external=False, ttl_seconds=300)
               if transport == 'hub' else nullcontext({'local_proxy_url': None, 'provider': None}))
    with context as route:
        stage(observer, 'warmup', provider=route['provider'])
        http = requests.Session(impersonate='chrome', trust_env=False,
                                proxies=dict.fromkeys(('http', 'https'), route['local_proxy_url']) if transport == 'hub' else {})
        try:
            df = fetch_timeline(http, terms, timeframe, geo, **({'observe': lambda name: stage(observer, name)} if observer is not None else {}))
            if df is not None:
                df.attrs['transport'] = {'service': 'vpn_hub' if transport == 'hub' else 'direct', 'provider': route['provider'], 'method': 'explore-api'}
            return df
        except Exception as exc:
            # Requests errors can contain proxy credentials. Keep HTTP status for
            # the collector's existing 429 cooldown without propagating the URL.
            error = RuntimeError('Google Trends (' + transport + ') failed: ' + type(exc).__name__)
            error.response = getattr(exc, 'response', None)
            raise error from None
        finally:
            http.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('terms', nargs='+')
    parser.add_argument('--geo', default='')
    parser.add_argument('--timeframe', default='today 12-m')
    parser.add_argument('--provider', default='auto', help='VPN Hub provider ID (default: auto)')
    parser.add_argument('--transport', choices=('hub', 'direct'), default='hub', help='Direct access must be selected explicitly; never an automatic fallback')
    parser.add_argument('--output', type=Path, default=ROOT / 'data' / 'collection')
    args = parser.parse_args()
    if not 1 <= len(args.terms) <= 5 or len(set(args.terms)) != len(args.terms):
        parser.error('Supply one to five distinct queries')
    from telemetry import Observation
    observer = Observation(args.terms, args.timeframe, args.geo, args.transport, args.provider)
    try:
        code, result = collect(args.terms, args.timeframe, args.geo, args.output.resolve(), provider=args.provider, transport=args.transport, observer=observer)
    finally:
        observer.close()
    print(json.dumps(result, ensure_ascii=True))
    return code


if __name__ == '__main__':
    sys.exit(main())
