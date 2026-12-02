import earnings_path  # Make the public workspace package available to standalone runs.
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
import pandas as pd
import requests
from collect_trends import collect, fetch_google
from telemetry import Observation
from trends_api import fetch_timeline


class TelemetryTests(unittest.TestCase):
    def observer(self):
        reporter=MagicMock()
        return Observation(['vpn'],'today 12-m','','hub','auto',reporter=reporter),reporter

    def test_success_cache_cooldown_busy_and_failure(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            out=Path(directory);now=time.time();frame=pd.DataFrame({'vpn':[10,20],'isPartial':[False,True]})
            observer,reporter=self.observer()
            code,result=collect(['vpn'],'today 12-m','',out,fetch=lambda *a:frame,now=now,observer=observer)
            self.assertEqual(code,0)
            self.assertEqual(reporter.done.call_args.kwargs['rows'],2)
            self.assertEqual(reporter.done.call_args.kwargs['complete_periods'],1)
            observer,reporter=self.observer()
            code,result=collect(['vpn'],'today 12-m','',out,fetch=lambda *a:self.fail('cache requested network'),now=now+1,observer=observer)
            self.assertTrue(reporter.done.call_args.kwargs['cache_hit'])
            observer,reporter=self.observer()
            code,result=collect(['other'],'today 12-m','',out,fetch=lambda *a:self.fail('cooldown requested network'),now=now+1,observer=observer)
            self.assertEqual(reporter.done.call_args.kwargs['status'],'cooldown')
            self.assertGreater(reporter.done.call_args.kwargs['retry_at'],now)
            (out/'.lock').touch()
            observer,reporter=self.observer()
            self.assertEqual(collect(['vpn'],'today 12-m','',out,observer=observer)[0],3)
            self.assertEqual(reporter.done.call_args.kwargs['status'],'busy')
            (out/'.lock').unlink()
            def fail(*a):
                response=requests.Response();response.status_code=429;response.headers['Retry-After']='301'
                raise requests.HTTPError('http://user:TOPSECRET@localhost',response=response)
            observer,reporter=self.observer()
            code,result=collect(['vpn'],'today 12-m','',out,fetch=fail,now=now+21601,observer=observer)
            fields=reporter.failed.call_args.kwargs
            self.assertEqual(code,2);self.assertEqual(fields['retry_after_seconds'],301)
            self.assertEqual(fields['status'],'rate_limited')
            self.assertNotIn('TOPSECRET',str(reporter.mock_calls))

    def test_broken_observer_preserves_output_and_lock_cleanup(self):
        broken=MagicMock();broken.stage.side_effect=RuntimeError('observer');broken.finish.side_effect=RuntimeError('observer')
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            out=Path(directory)
            code,result=collect(['vpn'],'today 12-m','',out,fetch=lambda *a:pd.DataFrame({'vpn':[12]}),observer=broken)
            self.assertEqual(code,0);self.assertEqual(result['rows'],1)
            self.assertTrue(Path(result['csv']).exists());self.assertFalse((out/'.lock').exists())

    def test_missing_sdk_does_not_fail_collection(self):
        with patch('telemetry.SDK',Path(__file__).parent/'missing-sdk.py'):
            observer=Observation(['vpn'],'today 12-m','','hub','auto')
        self.assertIsNone(observer.reporter)
        observer.stage('lease',waiting=True);observer.finish(0,{'status':'cached','rows':53});observer.close()

    def test_real_sdk_unavailable_endpoint_is_bounded(self):
        start=time.monotonic()
        observer=Observation(['vpn'],'today 12-m','','hub','auto',endpoint='http://127.0.0.1:1/api/events')
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            code,_=collect(['vpn'],'today 12-m','',Path(directory),fetch=lambda *a:pd.DataFrame({'vpn':[12]}),observer=observer)
        observer.close()
        self.assertEqual(code,0);self.assertLess(time.monotonic()-start,2.5)

    def test_failed_monitor_preserves_lease_release_and_no_fallback(self):
        observer=MagicMock();observer.stage.side_effect=RuntimeError('monitor')
        with patch('session_provider.VPNHubClient') as client,patch('curl_cffi.requests.Session') as session,patch('trends_api.fetch_timeline',side_effect=RuntimeError('network')):
            lease=client.return_value.session.return_value
            lease.__enter__.return_value={'provider':'test','local_proxy_url':'http://u:TOPSECRET@127.0.0.1:18888'}
            with self.assertRaises(RuntimeError) as e:fetch_google(['vpn'],'today 12-m','',observer=observer)
            self.assertNotIn('TOPSECRET',str(e.exception));lease.__exit__.assert_called_once();session.return_value.close.assert_called_once()
            self.assertEqual(session.call_count,1)

    def test_network_phase_notifications_do_not_change_protocol(self):
        http=MagicMock();warmup=MagicMock();explore=MagicMock();timeline=MagicMock()
        widget={'type':'fe_line_chart','request':{'range':'x'},'token':'TOPSECRET'}
        explore.text=f"JSON.parse('{json.dumps(widget)}')"
        timeline.status_code=200
        timeline.text=(Path(__file__).parent/'recovery/api-live-response.json').read_text()
        http.get.side_effect=[warmup,explore,timeline]
        steps=[]
        def observe(name):
            steps.append(name)
            if name=='explore':raise RuntimeError('monitor offline')
        frame=fetch_timeline(http,['vpn','proxy'],'today 12-m','',observe=observe)
        self.assertEqual(steps,['warmup','explore','timeline']);self.assertEqual(len(frame),53);self.assertEqual(http.get.call_count,3)
        self.assertNotIn('TOPSECRET',str(steps))


if __name__=='__main__':unittest.main()
