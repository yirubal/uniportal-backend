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

    @override_settings(AI_SERVICE_RETRY_SECONDS=60)
    @patch('apps.bot.providers.groq_questions', return_value=[])
    def test_service_failure_falls_back_and_sets_short_cooldown(self, groq):
        from .extractor import ProviderUnavailable
        self.gemini.side_effect = ProviderUnavailable('unavailable')
        before = timezone.now()
        self.assertEqual(self.call(), [])
        self.assertEqual(self.reserve.call_count, 2)
        cooldown = AIProviderCooldown.objects.get(pk='gemini:gemini-test')
        self.assertLess((cooldown.available_at-before).total_seconds(), 65)
        self.call()
        self.assertEqual(self.gemini.call_count, 1)

    @override_settings(AI_SERVICE_RETRY_SECONDS=60, AI_QUOTA_RETRY_SECONDS=1800)
    @patch('apps.bot.providers.groq_questions')
    def test_mixed_failure_retries_earliest_provider(self, groq):
        from .extractor import ProviderUnavailable
        self.gemini.side_effect = ProviderUnavailable()
        groq.side_effect = GeminiQuotaExceeded()
        with self.assertRaises(GenerationQuotaExceeded) as caught:
            self.call()
        self.assertLessEqual(caught.exception.delay, 61)
        self.assertGreaterEqual(caught.exception.delay, 59)

    @patch('apps.bot.providers.groq_questions')
    def test_budget_failure_prevents_fallback_request(self, groq):
        from .extractor import ProviderUnavailable
        self.gemini.side_effect = ProviderUnavailable()
        self.reserve.side_effect = [None, ValueError('budget exhausted')]
        with self.assertRaisesMessage(ValueError, 'budget exhausted'):
            self.call()
        groq.assert_not_called()

    @patch('apps.bot.providers.httpx.post')
    def test_groq_server_errors_are_temporary_and_sanitized(self, post):
        from .extractor import ProviderUnavailable
        for status in (500, 502, 503, 504):
            post.return_value = Mock(status_code=status, text='sensitive body')
            with self.assertRaisesMessage(ProviderUnavailable, 'temporarily unavailable'):
                groq_questions('prompt')

    @patch('apps.bot.providers.httpx.post')
    def test_groq_bad_credentials_are_not_service_failure(self, post):
        post.return_value = Mock(status_code=401)
        with self.assertRaises(ValueError):
            groq_questions('prompt')


class GeminiFailureClassificationTests(TestCase):
    @patch('google.genai.Client')
    def test_server_errors_and_network_timeouts_are_sanitized(self, client):
        import httpx
        from google.genai import errors
        from .extractor import _request_question_json, ProviderUnavailable
        for failure in [errors.ServerError(503, {'error': {'message': 'sensitive'}}),
                        errors.ServerError(504, {'error': {'message': 'sensitive'}}),
                        httpx.ReadTimeout('sensitive'), httpx.ConnectError('sensitive')]:
            client.return_value.models.generate_content.side_effect = failure
            with self.assertRaises(ProviderUnavailable) as caught:
                _request_question_json('test-key', 'test-prompt')
            self.assertNotIn('sensitive', str(caught.exception))

    @patch('google.genai.Client')
    def test_auth_errors_remain_permanent(self, client):
        from google.genai import errors
        from .extractor import _request_question_json
        client.return_value.models.generate_content.side_effect = errors.ClientError(401, {'error': {'message': 'secret'}})
        with self.assertRaises(ValueError):
            _request_question_json('test-key', 'prompt')
