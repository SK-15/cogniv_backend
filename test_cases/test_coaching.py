import unittest
from unittest import mock
from uuid import uuid4

from modules import coaching, llm
from test_cases.test_launch_hardening import SESSION, _ApiTest, _ctx

RESUME = (
    "Asha Rao\nSenior Backend Engineer\n\n"
    "EXPERIENCE\nAcme Pay - Backend Lead (2021-2024)\n- Led migration of a payments ledger to Postgres, cutting p99 latency 40%\n"
    "- Resolved a conflict between product and infra over a launch deadline by proposing a phased rollout\n\n"
    "Globex - Engineer (2018-2021)\n- Built Kafka consumers for fraud detection in Go\n- Mentored 3 junior engineers\n\n"
    "EDUCATION\nB.Tech Computer Science, 2018\n\n"
    "SKILLS\nPython, Go, Postgres, Kafka, AWS, Docker\n"
) + ("\nHobbies: chess, hiking, photography, cooking, travel.\n" * 60)


class ClassifyTest(unittest.TestCase):
    def test_types(self):
        c = coaching.classify_question
        self.assertEqual(c("Tell me about yourself"), "intro")
        self.assertEqual(c("Tell me about a time you disagreed with your manager"), "behavioral")
        self.assertEqual(c("Design a URL shortener that scales to 1B urls"), "system_design")
        self.assertEqual(c("Given an array of integers, return the indices of two numbers that sum to target"), "coding")
        self.assertEqual(c("Which is correct?\nA. foo\nB. bar\nC. baz"), "mcq")
        self.assertEqual(c("What is the difference between a process and a thread?"), "conceptual")
        self.assertEqual(c("What would you do if production went down at 3am?"), "situational")
        self.assertEqual(c("go deeper"), "general")


class ResumeRetrievalTest(unittest.TestCase):
    def test_short_resume_sent_whole(self):
        self.assertEqual(coaching.relevant_resume("Short resume", "anything"), "Short resume")

    def test_selects_relevant_chunk_and_stays_bounded(self):
        out = coaching.relevant_resume(RESUME, "Tell me about a Kafka fraud detection pipeline", "Backend Engineer")
        self.assertIn("Kafka consumers", out)
        self.assertIn("Asha Rao", out)  # header always kept
        self.assertLess(len(out), len(RESUME) / 2)

    def test_conflict_question_finds_conflict_story(self):
        out = coaching.relevant_resume(RESUME, "Describe a conflict with a stakeholder over a deadline")
        self.assertIn("phased rollout", out)


class SystemPromptTest(unittest.TestCase):
    def test_stable_prefix_is_question_independent(self):
        ctx = _ctx()
        ctx.update(resume_text=RESUME, job_title="Backend Engineer", job_description="Python, Postgres")
        a = coaching.build_system_prompt(ctx, "What is a mutex?")
        b = coaching.build_system_prompt(ctx, "Tell me about a time you led a project")
        self.assertEqual(a.stable, b.stable)
        self.assertTrue(str(a).startswith(a.stable))
        self.assertIn("Backend Engineer", a.stable)
        self.assertNotEqual(str(a), str(b))
        self.assertIn("behavioral", str(b))

    def test_earlier_questions_listed(self):
        p = coaching.build_system_prompt(_ctx(), "q?", earlier_questions=["What is Redis?"])
        self.assertIn("What is Redis?", str(p))


class HistoryTest(unittest.TestCase):
    def test_window_and_trim(self):
        rows = [{"query": f"q{i}", "response": "a" * 5000} for i in range(10)]
        turns, earlier = coaching.build_history(rows)
        self.assertEqual(len(turns), coaching.HISTORY_TURNS)
        self.assertEqual(earlier, [f"q{i}" for i in range(6)])
        self.assertLess(len(turns[0]["response"]), 1400)
        self.assertEqual(turns[-1]["query"], "q9")

    def test_skips_empty(self):
        self.assertEqual(coaching.build_history([{"query": "q", "response": ""}]), ([], []))


class AnthropicSystemTest(unittest.TestCase):
    def test_cache_breakpoint_on_stable_prefix(self):
        p = coaching.SystemPrompt("STABLE", "dynamic")
        blocks = llm._anthropic_system(p)
        self.assertEqual(blocks[0], {"type": "text", "text": "STABLE", "cache_control": {"type": "ephemeral"}})
        self.assertEqual(blocks[1]["text"], "dynamic")

    def test_plain_string_untouched(self):
        self.assertEqual(llm._anthropic_system("plain"), "plain")


class EndpointContextTest(_ApiTest):
    def test_answer_receives_history_and_personalised_prompt(self):
        seen = {}

        async def gen(question, system_prompt=None, **kw):
            seen.update(question=question, system=str(system_prompt), kw=kw)
            yield "ok"
        self.patch("select_stream", return_value=gen)
        self.patch("insert_interview_response", new=mock.AsyncMock())
        ctx = _ctx()
        ctx.update(resume_text=RESUME, job_title="Backend Engineer")
        self.patch("get_session_prompt_context", new=mock.AsyncMock(return_value=ctx))
        self.history.return_value = [{"query": "What is Redis?", "response": "An in-memory store."}]
        r = self.client.post("/ai-answer", json={"session_id": SESSION, "question": "give an example"})
        self.assertEqual(r.text, "ok")
        self.assertEqual(seen["kw"]["history"], [{"query": "What is Redis?", "response": "An in-memory store."}])
        self.assertIn("Backend Engineer", seen["system"])

    def test_no_history_means_no_kwarg(self):
        seen = {}

        async def gen(question, system_prompt=None, **kw):
            seen["kw"] = kw
            yield "ok"
        self.patch("select_stream", return_value=gen)
        self.patch("insert_interview_response", new=mock.AsyncMock())
        self.patch("get_session_prompt_context", new=mock.AsyncMock(return_value=_ctx()))
        self.client.post("/ai-answer", json={"session_id": SESSION, "question": "q?"})
        self.assertEqual(seen["kw"], {})


class FeedbackTest(_ApiTest):
    def test_saves(self):
        save = self.patch("set_response_feedback", new=mock.AsyncMock(return_value=True))
        r = self.client.post("/ai-answer/feedback", json={"response_id": str(uuid4()), "rating": -1, "note": "too long"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(save.await_args.args[2:], (-1, "too long"))

    def test_not_owner_404(self):
        self.patch("set_response_feedback", new=mock.AsyncMock(return_value=False))
        r = self.client.post("/ai-answer/feedback", json={"response_id": str(uuid4()), "rating": 1})
        self.assertEqual(r.status_code, 404)

    def test_bad_rating_422(self):
        r = self.client.post("/ai-answer/feedback", json={"response_id": str(uuid4()), "rating": 5})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()


class GeminiOnlyTest(unittest.TestCase):
    def setUp(self):
        # Without a Kimi key there is no fallback wrapper.
        patcher = mock.patch.object(llm.settings, "kimi_api_key", "")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_everything_routes_to_gemini(self):
        for p in ("openai", "anthropic", "claude", "", None, "gemini", "GEMINI", "bogus"):
            with self.subTest(p):
                self.assertEqual(llm.resolve_provider(p), "gemini")
                self.assertIs(llm.select_stream(p), llm.stream_gemini)

    def test_other_providers_can_be_reenabled(self):
        with mock.patch.object(llm, "ENABLED_PROVIDERS", {"gemini", "anthropic"}):
            self.assertIs(llm.select_stream("claude"), llm.stream_anthropic)
            self.assertIs(llm.select_stream("openai"), llm.stream_gemini)


class KimiFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, fn):
        return [c async for c in fn("q")]

    def test_wrapper_only_when_key_set(self):
        with mock.patch.object(llm.settings, "kimi_api_key", "k"):
            self.assertIsNot(llm.select_stream("gemini"), llm.stream_gemini)
        with mock.patch.object(llm.settings, "kimi_api_key", ""):
            self.assertIs(llm.select_stream("gemini"), llm.stream_gemini)

    async def test_falls_back_when_primary_fails_before_first_token(self):
        async def bad(*a, **k):
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
            yield
        async def good(*a, **k):
            yield "from "
            yield "kimi"
        self.assertEqual(await self._collect(llm._with_fallback(bad, good)), ["from ", "kimi"])

    async def test_no_fallback_after_text_started(self):
        async def half(*a, **k):
            yield "partial"
            raise RuntimeError("boom")
        async def good(*a, **k):
            yield "never"
        got = []
        with self.assertRaises(RuntimeError):
            async for c in llm._with_fallback(half, good)("q"):
                got.append(c)
        self.assertEqual(got, ["partial"])

    async def test_primary_ok_skips_fallback(self):
        async def ok(*a, **k):
            yield "gemini"
        calls = []
        async def fb(*a, **k):
            calls.append(1)
            yield "kimi"
        self.assertEqual(await self._collect(llm._with_fallback(ok, fb)), ["gemini"])
        self.assertEqual(calls, [])
