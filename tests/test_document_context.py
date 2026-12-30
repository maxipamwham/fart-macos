"""Context-driven document processing using an offline model fixture."""
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/backend'))
import document_analysis as analysis
import generate_long_index as generator
import local_ai
import model_responses


class ContextTests(unittest.TestCase):
    def test_same_source_changes_plan_with_context(self):
        source = "A sentence with details. " * 2200
        calls = []

        def count(payload):
            return sum(len(m["content"]) for m in payload["messages"]) // 4

        def respond(request, **options):
            payload = json.loads(request.data)
            calls.append(payload)
            result = {"choices":[{"message":{"content":"Complete result."},"finish_reason":"stop"}]}
            return io.BytesIO(json.dumps(result).encode())

        with (patch.object(local_ai,"active",local_ai.Connection("builtin",18080)),
              patch.object(local_ai,"authorize"), patch.object(local_ai,"open_request",respond),
              patch.object(model_responses,"prompt_cost",count),
              patch.object(threading.current_thread(),"response_limits",dict(token_mode="auto"),create=True),
              patch.object(local_ai.managed_engine.engine,"context",27648)):
            analysis.analyze(source,generator.ask)
            self.assertEqual(len(calls),1)
            self.assertEqual(calls[0]["messages"][1]["content"],source)
            calls.clear()
            local_ai.managed_engine.engine.context=8192
            analysis.analyze(source,generator.ask)
            self.assertGreater(len(calls),2)
            self.assertTrue(all(count(p)+p["max_tokens"]+512<=8192 for p in calls))
            self.assertEqual("".join(p["messages"][1]["content"].split("\n",1)[1] for p in calls[:-1]),source)
            self.assertIn(analysis.INTRO,calls[-1]["messages"][1]["content"])

    def test_external_limit_and_no_retry_after_cutoff(self):
        from unittest.mock import Mock
        error=HTTPError("http://localhost",400,"Bad request",{},io.BytesIO(b"context_length_exceeded"))
        ask=Mock(side_effect=[error,"left","right","combined"])
        self.assertEqual(analysis.analyze("small sample",ask),"combined")
        ask=Mock(side_effect=model_responses.TruncatedResponse("cut off"))
        with self.assertRaises(model_responses.TruncatedResponse):
            analysis.analyze("one"*5000,ask)
        ask.assert_called_once()

    def test_stop_when_synthesis_cannot_shrink(self):
        def ask(instruction, text):
            if instruction==analysis.DOCUMENT_CARD:
                raise model_responses.InputTooLarge()
            return text
        with self.assertRaisesRegex(model_responses.InputTooLarge,"condensed"):
            analysis.analyze("First page. Last page.",ask)
