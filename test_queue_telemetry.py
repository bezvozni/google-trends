"""Producer contract tests: no Google, Hub or production event bus requests."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import queue_worker as q


class QueueTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.db = q.connect(Path(self.tmp.name) / "queue.sqlite")
        self.addCleanup(self.db.close)
        self.reporter = Mock()
        self.addCleanup(patch.stopall)
        patch.object(q, "_reporter", self.reporter).start()
        if hasattr(q, "_query_context"):
            patch.object(q, "_query_context", {}).start()
        with self.db:
            q.enqueue(self.db, ["vpn price"], parent="vpn", depth=1)
            # Explicit seed eligibility preserves the original provenance fixture.
            q.enqueue(self.db, ["vpn price"])

    def frame(self, term):
        return pd.DataFrame({term: [20, 50], "isPartial": [False, True]},
                            index=pd.to_datetime(["2026-01-01", "2026-01-08"]))

    def test_terms_provenance_and_scope_survive_every_phase_and_snapshot(self):
        def fetch(term, discover):
            for phase in ("VPN lease", "warmup", "explore", "timeline", "suggestions"):
                q.report("step", phase, provider="test-route")
            return self.frame(term), ["vpn", "VPN", "vpn price"], "test-route", None, 0
        self.assertEqual(q.step(self.db, fetch), "saved")
        saved = self.reporter.step.call_args.kwargs
        self.assertEqual(saved["terms"], ["vpn price"])
        self.assertEqual(saved["parent"], "vpn")
        self.assertEqual(saved["depth"], 1)
        self.assertEqual(saved["attempt"], 1)
        self.assertEqual(saved["geo"], "US")
        self.assertEqual(saved["timeframe"], self.db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0])
        self.assertEqual(saved["rows"], 2)
        self.assertEqual(saved["complete_periods"], 1)
        self.assertEqual(saved["suggestions_added"], ["vpn"])
        self.assertEqual(saved["suggestions_skipped"], 2)
        self.assertEqual(saved["query_state"], "done")
        self.assertFalse(saved["active"])
        self.assertGreaterEqual(saved["duration_seconds"], 0)
        self.assertFalse(saved["cache_hit"])
        for call in self.reporter.step.call_args_list:
            self.assertEqual(call.kwargs["terms"], ["vpn price"])
            self.assertEqual(call.kwargs["parent"], "vpn")
        q.report("event", "state_snapshot", **q.snapshot(self.db, "saved"))
        snapshot = self.reporter.event.call_args.kwargs
        for field in ("terms", "parent", "provider", "rows", "complete_periods", "suggestions_added"):
            self.assertEqual(snapshot[field], saved[field])

    def test_failed_query_has_context_stage_and_real_retry_deadline(self):
        def fail(term, discover):
            q.report("step", "explore", provider="test-route")
            error = RuntimeError("http://user:TOPSECRET@localhost")
            error.response = SimpleNamespace(status_code=429)
            raise error
        self.assertEqual(q.step(self.db, fail), "error")
        fields = self.reporter.failed.call_args.kwargs
        self.assertEqual(fields["terms"], ["vpn price"])
        self.assertEqual(fields["provider"], "test-route")
        self.assertEqual(fields["failed_stage"], "explore")
        self.assertEqual(fields["http_status"], 429)
        # Google's 429 pauses the whole gateway; the term waits as long, unspent.
        self.assertEqual(fields["retry_scope"], "gateway")
        row = self.db.execute('SELECT ready_at,attempts FROM query').fetchone()
        self.assertEqual(fields["query_retry_at"], row[0])
        self.assertEqual(fields["route_retry_at"], row[0])
        self.assertGreater(row[0] - fields["finished_at"], q.RATE_LIMIT_PAUSE - 2)
        self.assertEqual(row[1], 0)
        self.assertFalse(q.gateway_ready(self.db))
        self.assertEqual(fields["query_state"], "pending")
        self.assertFalse(fields["active"])
        self.assertNotIn("TOPSECRET", str(self.reporter.mock_calls))
        q.report("event", "state_snapshot", **q.snapshot(self.db, "error"))
        self.assertEqual(self.reporter.event.call_args.kwargs["terms"], ["vpn price"])

    def test_regular_error_reports_actual_database_retry_and_exhaustion(self):
        with self.db:
            self.db.execute("UPDATE query SET attempts=4")
        self.assertEqual(q.step(self.db, lambda *a: (_ for _ in ()).throw(ValueError())), "error")
        fields = self.reporter.failed.call_args.kwargs
        row = self.db.execute("SELECT state,ready_at FROM query").fetchone()
        self.assertEqual(fields["attempt"], 5)
        self.assertEqual(fields["query_state"], "failed")
        self.assertEqual(fields["retry_scope"], "none")
        self.assertFalse(fields["will_retry"])
        self.assertEqual(fields["query_retry_at"], row["ready_at"])
        self.assertEqual(fields["query_state"], row["state"])

    def test_next_query_never_inherits_previous_result_or_provenance(self):
        self.assertEqual(q.step(self.db, lambda term, discover:
            (self.frame(term), [], "old-route", None, 0)), "saved")
        with self.db:
            q.enqueue(self.db, ["second"])
        def second(term, discover):
            fields = self.reporter.step.call_args.kwargs
            self.assertEqual(fields["terms"], ["second"])
            self.assertIsNone(fields["parent"])
            self.assertIsNone(fields["provider"])
            self.assertNotIn("rows", fields)
            self.assertNotIn("suggestions_added", fields)
            return self.frame(term), [], "new-route", None, 0
        self.assertEqual(q.step(self.db, second), "saved")

    def test_idle_snapshot_clears_current_query(self):
        self.assertEqual(q.step(self.db, lambda term, discover:
            (self.frame(term), [], "test-route", None, 0)), "saved")
        self.assertEqual(q.step(self.db, lambda *a: self.fail("idle fetched")), "idle")
        q.report("event", "state_snapshot", **q.snapshot(self.db, "idle"))
        fields = self.reporter.event.call_args.kwargs
        self.assertEqual(fields["terms"], [])
        self.assertFalse(fields["active"])
        self.assertIsNone(fields["provider"])

    def test_network_callbacks_keep_terms_and_do_not_export_credentials(self):
        # A gateway session whose route carries a credential-looking value must not leak it.
        http = SimpleNamespace(route="test-route", key="http://u:TOPSECRET@localhost")
        def timeline(session, terms, timeframe, geo, observe):
            self.assertIs(session, http)
            for phase in ("warmup", "explore", "timeline"):
                observe(phase)
            return self.frame(terms[0])
        with patch("trends_api.fetch_timeline", side_effect=timeline):
            self.assertEqual(q.step(self.db, lambda term, discover: q.fetch(term, discover, session=http)), "saved")
        for call in self.reporter.step.call_args_list:
            self.assertEqual(call.kwargs["terms"], ["vpn price"])
        self.assertIn("test-route", str(self.reporter.mock_calls))
        self.assertNotIn("TOPSECRET", str(self.reporter.mock_calls))


    def test_no_route_keeps_pending_candidate_without_claiming_a_request(self):
        q.pause_gateway(self.db, 60)
        self.assertEqual(q.step(self.db), "no_route")
        q.report("event", "state_snapshot", **q.snapshot(self.db, "no_route"),
                 waiting_reason="no available route", check_after_seconds=10)
        fields = self.reporter.event.call_args.kwargs
        self.assertEqual(fields["terms"], ["vpn price"])
        self.assertEqual(fields["attempt"], 0)
        self.assertEqual(fields["query_state"], "pending")
        self.assertFalse(fields["active"])
        self.assertIsNone(fields["provider"])
        self.assertEqual(fields["waiting_reason"], "no available route")

    def test_real_sdk_intake_persists_context_across_wait_and_reopen(self):
        import importlib.util
        import threading
        from http.server import ThreadingHTTPServer
        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        base = Path("<PC>/web-monitors")
        bus = load("isolated_trends_intake", base / "event_bus/server.py")
        sdk = load("isolated_trends_sdk", base / "kit/track.py")
        directory = Path(self.tmp.name)
        with patch.object(bus, "ROOT", directory):
            store = bus.Store(directory / "events.sqlite")
        http = ThreadingHTTPServer(("127.0.0.1", 0), bus.Handler)
        http.store = store
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        reporter = sdk.Reporter("google-trends", heartbeat=60,
                                endpoint=f"http://127.0.0.1:{http.server_port}/api/events")
        try:
            with patch.object(q, "_reporter", reporter):
                def fetch(term, discover):
                    q.report("step", "explore", provider="isolated-route")
                    return self.frame(term), ["vpn cost"], "isolated-route", None, 0
                self.assertEqual(q.step(self.db, fetch), "saved")
                q.report("event", "state_snapshot", **q.snapshot(self.db, "saved"))
                with q.waiting("test wait"):
                    q.report("event", "state_snapshot", **q.snapshot(self.db, "saved"))
            self.assertTrue(reporter.flush(3))
            self.assertEqual(reporter.dropped, 0)
            queue = next(w for w in store.snapshot("google-trends")["workers"] if w["worker"] == "queue")
            self.assertEqual(queue["values"]["terms"], ["vpn price"])
            self.assertEqual(queue["values"]["suggestions_added"], ["vpn cost"])
            self.assertEqual(queue["values"]["complete_periods"], 1)
            for event in store.history("google-trends", limit=100):
                d = event["data"]
                if d["worker"] == "queue" and "values" in d:
                    self.assertEqual(d["values"]["terms"], ["vpn price"])
                    self.assertLess(len(json.dumps(event).encode()), 65536)
            reporter.close()
            store.close()
            with patch.object(bus, "ROOT", directory):
                store = bus.Store(directory / "events.sqlite")
            queue = next(w for w in store.snapshot("google-trends")["workers"] if w["worker"] == "queue")
            self.assertEqual(queue["values"]["provider"], "isolated-route")
        finally:
            reporter.close()
            http.shutdown()
            thread.join(2)
            http.server_close()
            store.close()


if __name__ == "__main__":
    unittest.main()
