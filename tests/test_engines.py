"""Offline tests for engines module. Run: python3 -m unittest discover tests"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import engines
from engines import Answer, _provider_citations


def _payload(**extra) -> dict:
    return {"choices": [{"message": {"content": "text"}}], **extra}


class TestProviderCitations(unittest.TestCase):
    def test_empty_when_absent(self):
        self.assertEqual(_provider_citations(_payload()), [])

    def test_perplexity_string_list(self):
        p = _payload(citations=["https://a.com/1", "https://b.com/2"])
        self.assertEqual(_provider_citations(p), ["https://a.com/1", "https://b.com/2"])

    def test_citation_objects(self):
        p = _payload(citations=[{"url": "https://a.com/1"}])
        self.assertEqual(_provider_citations(p), ["https://a.com/1"])

    def test_openai_annotations(self):
        p = {"choices": [{"message": {"content": "text", "annotations": [
            {"type": "url_citation", "url_citation": {"url": "https://a.com/1", "title": "A"}},
        ]}}]}
        self.assertEqual(_provider_citations(p), ["https://a.com/1"])

    def test_flat_annotation_shape(self):
        p = {"choices": [{"message": {"content": "text", "annotations": [
            {"type": "url_citation", "url": "https://a.com/1"},
        ]}}]}
        self.assertEqual(_provider_citations(p), ["https://a.com/1"])

    def test_deduped(self):
        p = {"choices": [{"message": {"content": "text", "annotations": [
            {"type": "url_citation", "url_citation": {"url": "https://a.com/1"}},
        ]}}], "citations": ["https://a.com/1", "https://b.com/2"]}
        self.assertEqual(_provider_citations(p), ["https://a.com/1", "https://b.com/2"])

    def test_malformed_ignored(self):
        p = _payload(citations=[None, {}, {"title": "no url"}, "https://ok.com"])
        self.assertEqual(_provider_citations(p), ["https://ok.com"])


class TestAnswer(unittest.TestCase):
    def test_not_truncated_by_default(self):
        self.assertFalse(Answer("text", []).truncated)

    def test_truncation_flag(self):
        self.assertTrue(Answer("text", [], True).truncated)


class _Resp:
    def __init__(self, payload=None, headers=None):
        self._payload, self.headers = payload, headers or {}

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _answer(text="Asana is good.", urls=("https://asana.com/x",), **extra):
    return {"choices": [{"message": {"content": text, "annotations": [
        {"type": "url_citation", "url_citation": {"url": u}} for u in urls]}, **extra}]}


class TestAskEngine(unittest.TestCase):
    def _ask(self, engine, payload):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test", "MOCK_MODE": "0"}), \
                mock.patch.object(engines.httpx, "post", return_value=_Resp(payload)) as post:
            answer = engines.ask_engine(engine, "q")
        return answer, post.call_args.kwargs["json"]

    def test_gemini_uses_native_google_search(self):
        _, body = self._ask("gemini", _answer())
        self.assertEqual(body["model"], "google/gemini-3.8-flash")
        self.assertEqual(body["tools"], [{"type": "openrouter:web_search",
                                          "parameters": {"engine": "native"}}])
        self.assertIn("Search the web", body["messages"][0]["content"])
        self.assertEqual(body["max_tokens"], 3000)

    def test_claude_searches_natively_with_a_cap(self):
        _, body = self._ask("claude", _answer())
        self.assertEqual(body["model"], "anthropic/claude-haiku-5.5")
        self.assertNotIn("Search the web", body["messages"][0]["content"])
        params = body["tools"][0]["parameters"]
        self.assertEqual((params["engine"], params["max_uses"]), ("native", 2))
        self.assertEqual(body["provider"]["only"], ["anthropic", "claude-on-aws"])

    def test_chatgpt_and_perplexity_requests_unchanged(self):
        for engine in ("chatgpt", "perplexity"):
            _, body = self._ask(engine, _answer())
            self.assertEqual(set(body), {"model", "messages", "max_tokens"})
            self.assertEqual(body["max_tokens"], 1600)

    def test_truncation_detected(self):
        answer, _ = self._ask("gemini", _answer(finish_reason="length"))
        self.assertTrue(answer.truncated)

    def test_empty_answer_raises(self):
        for text in ("", "  ", None):
            with self.assertRaises(RuntimeError):
                self._ask("gemini", _answer(text=text))

    def test_error_inside_200_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no longer available"):
            self._ask("gemini", {"error": {"message": "no longer available"}})
        with self.assertRaises(RuntimeError):
            self._ask("gemini", _answer(error={"message": "upstream"}))

    def test_no_sources_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no sources"):
            self._ask("claude", _answer(urls=()))


class TestGoogleRedirects(unittest.TestCase):
    RAW = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"

    def _cites(self, title="asana.com", **get):
        payload = {"choices": [{"message": {"content": "t", "annotations": [
            {"type": "url_citation", "url_citation": {"url": self.RAW, "title": title}}]}}]}
        with mock.patch.object(engines.httpx, "get", **get):
            return _provider_citations(payload)

    def test_resolved_to_target(self):
        r = _Resp(headers={"location": "https://asana.com/guide"})
        self.assertEqual(self._cites(return_value=r), ["https://asana.com/guide"])

    def test_falls_back_to_domain_title(self):
        err = engines.httpx.ConnectError("down")
        self.assertEqual(self._cites(side_effect=err), ["https://asana.com"])

    def test_dropped_when_unknown(self):
        self.assertEqual(self._cites(title="Best tools", return_value=_Resp()), [])

    def test_normal_urls_are_not_fetched(self):
        with mock.patch.object(engines.httpx, "get") as get:
            self.assertEqual(_provider_citations(_answer()), ["https://asana.com/x"])
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
