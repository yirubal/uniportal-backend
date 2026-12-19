from unittest.mock import Mock, patch
from django.test import TestCase, override_settings
from django.utils import timezone
from datetime import timedelta
from .extractor import GeminiQuotaExceeded
from .models import AIProviderCooldown, QuestionExtraction
from .providers import generate_with_fallback, groq_questions, GenerationQuotaExceeded


@override_settings(GROQ_API_KEY='test', GROQ_MODEL='test-model', GEMINI_MODEL='gemini-test')
class ProviderTests(TestCase):
    def setUp(self):
        self.job = QuestionExtraction.objects.create(source_hash='a'*64, source_text='source', version='test')
        self.reserve = Mock()
        self.gemini = Mock(return_value=[{'question': 'gemini'}])

    def call(self):
        return generate_with_fallback(self.job, 'prompt', self.gemini, self.reserve)

    @patch('apps.bot.providers.groq_questions')
    def test_primary_success_does_not_call_fallback(self, groq):
        self.assertEqual(self.call(), [{'question': 'gemini'}])
        groq.assert_not_called()
        self.reserve.assert_called_once()

    @patch('apps.bot.providers.groq_questions', return_value=[{'question': 'groq'}])
    def test_quota_falls_back_and_other_jobs_skip_cooled_provider(self, groq):
        self.gemini.side_effect = GeminiQuotaExceeded()
        self.assertEqual(self.call(), [{'question': 'groq'}])
        self.assertEqual(self.reserve.call_count, 2)
        self.call()
        self.assertEqual(self.gemini.call_count, 1)
        self.assertEqual(self.reserve.call_count, 3)
        self.job.refresh_from_db()
        self.assertEqual(self.job.last_provider, 'groq:test-model')

    @patch('apps.bot.providers.groq_questions', side_effect=GeminiQuotaExceeded())
    def test_both_exhausted_do_not_repeat_requests(self, groq):
        self.gemini.side_effect = GeminiQuotaExceeded()
        with self.assertRaises(GenerationQuotaExceeded): self.call()
        with self.assertRaises(GenerationQuotaExceeded): self.call()
        self.assertEqual(self.reserve.call_count, 2)

    @patch('apps.bot.providers.groq_questions')
    def test_invalid_primary_output_does_not_trigger_fallback(self, groq):
        self.gemini.side_effect = ValueError('invalid')
        with self.assertRaises(ValueError): self.call()
        groq.assert_not_called()

    def test_expired_cooldown_retries_primary(self):
        AIProviderCooldown.objects.create(provider='gemini:gemini-test', available_at=timezone.now()-timedelta(seconds=1))
        self.call()
        self.gemini.assert_called_once()

    @patch('apps.bot.providers.httpx.post')
    def test_truncated_output_is_rejected(self, post):
        post.return_value = Mock(status_code=200, content=b'{}')
        post.return_value.json.return_value = {'choices':[{'finish_reason':'length','message':{'content':'{"questions": []}'}}]}
        with self.assertRaisesMessage(ValueError, 'incomplete'): groq_questions('prompt')

    @patch('apps.bot.providers.httpx.post')
    def test_json_object_unwrapped(self, post):
        post.return_value = Mock(status_code=200, content=b'{}')
        post.return_value.json.return_value = {'choices':[{'finish_reason':'stop','message':{'content':'{"questions": []}'}}]}
        self.assertEqual(groq_questions('prompt'), [])
