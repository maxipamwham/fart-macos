"""Completion boundaries using local fixtures, without querying LM Studio."""
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/backend'))
import generate_long_index
import model_responses
import video_frame_worker_original
import video_live_workers
import video_options
from registration import sha256


class ResponseTest(unittest.TestCase):
    def test_finish_reasons(self):
        def read(reason, text, used=1):
            return model_responses.read_answer(
                {'choices': [{'finish_reason':reason, 'message':{'content':text}}],
                 'usage':{'completion_tokens':used}}, 'text', 100)
        for reason in ('length', 'max_tokens', 'max_output_tokens'):
            for text in ('', None, 'Looks finished.'):
                with self.assertRaises(model_responses.TruncatedResponse):
                    read(reason, text)
        with self.assertRaises(model_responses.TruncatedResponse):
            read(None, 'unfinished', 100)
        self.assertEqual(read('stop', ' Complete ', 100), 'Complete')
        self.assertEqual(read(None, 'Legacy'), 'Legacy')
        for reason, text in [('stop',''), ('content_filter','blocked'), ('tool_calls','partial')]:
            with self.assertRaises(ValueError):
                read(reason, text)

    def test_limits_reach_adapters(self):
        calls = []
        def respond(req, **kwargs):
            calls.append(json.loads(req.data)['max_tokens'])
            return io.BytesIO(b'{"choices":[{"finish_reason":"length","message":{"content":"cut"}}]}')
        with tempfile.TemporaryDirectory() as tmp, patch('local_ai.open_request', respond), patch.object(
                threading.current_thread(), 'response_limits', dict(text_tokens=1024, vision_tokens=3072), create=True):
            frame = Path(tmp)/'frame.jpg'
            frame.write_bytes(b'fixture')
            for ask in (generate_long_index.ask, video_live_workers.ask):
                with self.assertRaises(model_responses.TruncatedResponse):
                    ask('summary','source', max_tokens=120)
            with self.assertRaises(model_responses.TruncatedResponse):
                video_frame_worker_original.analyze(frame)
        self.assertEqual(calls, [1024,1024,3072])

    def test_known_frame_revision_only(self):
        digest = sha256(Path(video_frame_worker_original.__file__))
        self.assertTrue(video_options.compatible_worker(video_options.LEGACY_WORKER, digest))
        self.assertFalse(video_options.compatible_worker(video_options.LEGACY_WORKER, 'unexpected'))


class AutomaticBudgetTest(unittest.TestCase):
    def test_budget_and_template_switch(self):
        import local_ai
        engine = local_ai.managed_engine.engine
        config = model_responses.limits(dict(token_mode="auto", reasoning="off"))
        payload = dict(messages=[dict(role="user", content=[
            dict(type="text", text="Read"), dict(type="image_url", image_url={"url":"private"})])])
        with patch.object(local_ai, "active", local_ai.Connection("builtin", 18080)), \
             patch.multiple(engine, context=8192, thinking=True), \
             patch.object(model_responses, "engine_post", side_effect=[
                 {"prompt":"Read"}, {"tokens":[1,2,3]}]) as probe:
            cap = model_responses.budget(payload, "vision", config, 2048)
            self.assertEqual(cap, 8192 - 4096 - 512 - 3)
            self.assertFalse(payload["chat_template_kwargs"]["enable_thinking"])
            self.assertNotIn("private", str(probe.call_args_list))
            self.assertFalse(probe.call_args_list[0].args[1]["chat_template_kwargs"]["enable_thinking"])

    def test_manual_context_and_incompatible_model(self):
        import local_ai
        config = dict(token_mode="manual", reasoning="default")
        with patch.object(local_ai, "active", local_ai.Connection("builtin", 18080)), \
             patch.multiple(local_ai.managed_engine.engine, context=4096, thinking=False), \
             patch.object(model_responses, "prompt_cost", return_value=2048):
            payload = {}
            self.assertEqual(model_responses.budget(payload, "text", config, 1024), 1024)
            self.assertNotIn("chat_template_kwargs", payload)
            with self.assertRaisesRegex(ValueError, "Manual text limit"):
                model_responses.budget(payload, "text", config, 2048)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                model_responses.budget(payload, "text", dict(config, reasoning="off"), 1024)
        for values in ({"token_mode":"bad"}, {"reasoning":"yes"}):
            with self.assertRaises(ValueError):
                model_responses.limits(values)

    def test_adaptive_section_preserves_both_halves(self):
        import highlights
        def ask(instruction, text, **kwargs):
            if len(text) > 1500:
                raise model_responses.InputTooLarge()
            return " ".join(word for word in ("FIRST","LAST") if word in text)
        self.assertEqual(highlights.summarize([("Test","FIRST"+"x"*2200+"LAST")],ask),"FIRST LAST")

    def test_reasoning_alone_is_not_an_answer(self):
        with self.assertRaisesRegex(ValueError, "without a final answer"):
            model_responses.read_answer({"choices":[{"finish_reason":"stop",
                "message":{"content":"","reasoning_content":"internal"}}]}, "text", 2048)
