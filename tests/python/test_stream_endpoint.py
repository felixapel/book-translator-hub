import os
import unittest
import json
from unittest.mock import patch

os.environ.setdefault("BT_AUTH_MODE", "disabled")
os.environ.setdefault("BT_ALLOW_INSECURE_AUTH", "true")

import server


class StreamEndpointTests(unittest.TestCase):
    def setUp(self):
        self.app = server.app.test_client()

    def test_stream_rejects_non_json(self):
        resp = self.app.post("/translate/stream", data="not json", content_type="text/plain")
        self.assertEqual(resp.status_code, 400)

    def test_stream_rejects_missing_text(self):
        resp = self.app.post("/translate/stream", json={"source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 400)

    def test_stream_empty_text_returns_sse(self):
        resp = self.app.post("/translate/stream", json={"text": "", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        data = resp.get_data(as_text=True)
        self.assertIn("event: done", data)

    def test_stream_source_equals_target_returns_echo(self):
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "English"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        data = resp.get_data(as_text=True)
        self.assertIn("Hello world", data)
        self.assertIn("source==target", data)

    @patch("server._cache_lookup")
    def test_stream_cached_hit(self, mock_lookup):
        mock_lookup.return_value = "Hola mundo en cache"
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        data = resp.get_data(as_text=True)
        self.assertIn("Hola mundo en cache", data)
        self.assertIn('"cached": true', data)

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_fresh_generator(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [("Hola", "local"), (" mundo", "local")]
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        data = resp.get_data(as_text=True)
        self.assertIn("Hola", data)
        self.assertIn(" mundo", data)
        self.assertIn("event: done", data)
        self.assertTrue(mock_put_cache.called)

    def test_interrupted_provider_stream_emits_error_and_skips_cache(self):
        import translator
        from tests.python.test_stream_provider import StreamResponse, sse

        provider = translator._Provider("local", "fixture", "")
        with (
            patch("server._cache_lookup", return_value=None),
            patch("server.put_cache") as put_cache,
            patch.object(translator, "_primary_provider", provider),
            patch.object(translator, "_fallback_provider", None),
            patch.object(translator, "_provider_post",
                         return_value=StreamResponse(sse("partial", done=False))),
        ):
            response = self.app.post("/translate/stream", json={
                "text": "Source paragraph", "source_lang": "English", "target_lang": "Spanish",
            })
            data = response.get_data(as_text=True)
        self.assertIn("partial", data)
        self.assertIn("provider_stream_interrupted", data)
        self.assertNotIn("event: done", data)
        put_cache.assert_not_called()

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    def test_stream_preserves_provider_rate_limit_code_and_retry(self, mock_stream, mock_lookup):
        from translator import ProviderUnavailableError
        mock_stream.side_effect = ProviderUnavailableError(
            "limited",
            error_code="provider_rate_limited",
            retry_after_seconds=7,
        )
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_data(as_text=True)
        self.assertIn("event: error", data)
        self.assertIn("provider_rate_limited", data)
        self.assertIn("7", data)

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    def test_stream_preserves_work_budget_rejection(self, mock_stream, mock_lookup):
        from work_budget import WorkBudgetExceeded
        mock_stream.side_effect = WorkBudgetExceeded("queue")
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_data(as_text=True)
        self.assertIn("event: error", data)
        self.assertIn("work_budget_exhausted", data)

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_enforces_response_byte_cap(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [("Hola mundo excesivo", "local")]
        with patch.object(server, "BT_MAX_UPSTREAM_RESPONSE_BYTES", 4):
            resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_data(as_text=True)
        self.assertIn("event: error", data)
        self.assertIn("response_too_large", data)
        self.assertNotIn("event: done", data)
        mock_put_cache.assert_not_called()

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_enforces_total_deadline_before_any_event(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [("Uno", "local"), ("Dos", "local"), ("Tres", "local")]
        # A negative cap is already exceeded at the stream's first clock
        # check, so the stream must terminate before any delta is emitted.
        with patch.object(server, "BT_STREAM_TOTAL_DEADLINE_SECONDS", -1.0):
            resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
            data = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("event: error", data)
        self.assertIn("stream_deadline_exceeded", data)
        self.assertNotIn("event: done", data)
        self.assertNotIn("Uno", data)
        mock_put_cache.assert_not_called()

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_stops_emitting_once_the_deadline_passes_mid_stream(self, mock_put_cache, mock_stream, mock_lookup):
        clock = {"now": 0.0}

        def scripted_provider(*args, **kwargs):
            # Each resumed provider iteration advances the fake clock past
            # the previous chunk: the first two deltas sit inside the 10s
            # cap and the third crosses it. The stream runs on scripted
            # time only — no real sleeps, no timing margin anywhere.
            yield "Uno", "local"
            clock["now"] = 5.0
            yield "Dos", "local"
            clock["now"] = 100.0
            yield "Tres", "local"

        mock_stream.side_effect = scripted_provider
        with patch.object(server, "BT_STREAM_TOTAL_DEADLINE_SECONDS", 10.0), \
             patch("server.time.monotonic", new=lambda: clock["now"]):
            resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
            data = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Uno", data)
        self.assertIn("Dos", data)
        self.assertNotIn("Tres", data)
        self.assertIn("stream_deadline_exceeded", data)
        self.assertNotIn("event: done", data)
        mock_put_cache.assert_not_called()

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_full_sequence_survives_a_generous_deadline(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [("Hola", "local"), (" mundo", "local")]
        with patch.object(server, "BT_STREAM_TOTAL_DEADLINE_SECONDS", 3600.0):
            resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
            data = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Hola", data)
        self.assertIn(" mundo", data)
        self.assertIn("event: done", data)
        self.assertNotIn("event: error", data)
        self.assertTrue(mock_put_cache.called)

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_never_caches_blank_output(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [(" ", "local"), ("\n", "local")]
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        data = resp.get_data(as_text=True)
        self.assertIn("event: error", data)
        self.assertIn("invalid_provider_response", data)
        self.assertNotIn("event: done", data)
        mock_put_cache.assert_not_called()

    @patch("server._cache_lookup", return_value=None)
    @patch("server.translate_text_stream")
    @patch("server.put_cache")
    def test_stream_caches_the_same_normalized_text_as_single_requests(self, mock_put_cache, mock_stream, mock_lookup):
        mock_stream.return_value = [("  Hola", "local"), (" mundo \n", "local")]
        resp = self.app.post("/translate/stream", json={"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"})
        data = resp.get_data(as_text=True)
        self.assertIn('"translated": "Hola mundo"', data)
        mock_put_cache.assert_called_once()
        self.assertEqual(mock_put_cache.call_args.args[3], "Hola mundo")


if __name__ == "__main__":
    unittest.main()
