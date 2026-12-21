"""Quota and availability fallback for practice generation; no source text or credentials in errors."""
import json
from datetime import timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from .extractor import GeminiQuotaExceeded, ProviderUnavailable


class GenerationQuotaExceeded(Exception):
    def __init__(self, message, delay=None):
        self.delay = delay
        super().__init__(message)


def groq_questions(prompt):
    try:
        response = httpx.post(
            'https://api.groq.com/openai/v1/chat/completions',
            headers={'Authorization': f'Bearer {settings.GROQ_API_KEY}'},
            json={'model': settings.GROQ_MODEL, 'max_completion_tokens': 8000,
                  'response_format': {'type': 'json_object'},
                  'messages': [
                      {'role': 'system', 'content': 'Return a JSON object with a questions array. Wrap the requested question array in that object.'},
                      {'role': 'user', 'content': prompt}]}, timeout=60,
        )
    except (httpx.TimeoutException, httpx.NetworkError):
        raise ProviderUnavailable('Groq connection failed; retry later.') from None
    if 500 <= response.status_code < 600:
        raise ProviderUnavailable('Groq temporarily unavailable; retry later.')
    if response.status_code == 429:
        raise GeminiQuotaExceeded('Groq quota reached.')
    if response.status_code != 200:
        raise ValueError('Groq rejected generation; check model, account limits and configuration.')
    if len(response.content) > 1000000:
        raise ValueError('Groq response exceeds output limit.')
    try:
        choice = response.json()['choices'][0]
        if choice['finish_reason'] != 'stop':
            raise ValueError('Incomplete generation')
        rows = json.loads(choice['message']['content'])['questions']
        if not isinstance(rows, list):
            raise ValueError('Invalid question array')
        return rows
    except (ValueError, KeyError, IndexError, TypeError):
        raise ValueError('Groq returned incomplete or invalid questions; review required.') from None


def generate_with_fallback(job, prompt, gemini_request, reserve):
    from .models import AIProviderCooldown, QuestionExtraction
    # Keep the old Gemini-only path unchanged until fallback is configured.
    if not settings.GROQ_API_KEY:
        reserve()
        return gemini_request(settings.GEMINI_API_KEY, prompt)
    providers = [('gemini', settings.GEMINI_MODEL, lambda: gemini_request(settings.GEMINI_API_KEY, prompt)),
                 ('groq', settings.GROQ_MODEL, lambda: groq_questions(prompt))]
    retry_times = []
    for name, model, request in providers:
        key = f'{name}:{model}'
        cooldown = AIProviderCooldown.objects.filter(pk=key, available_at__gt=timezone.now()).first()
        if cooldown:
            retry_times.append(cooldown.available_at)
            continue
        reserve()  # Each actual HTTP attempt consumes the job budget, including fallback.
        QuestionExtraction.objects.filter(pk=job.pk, claim_token=job.claim_token).update(last_provider=key)
        try:
            return request()
        except (GeminiQuotaExceeded, ProviderUnavailable) as exc:
            delay = (settings.AI_QUOTA_RETRY_SECONDS if isinstance(exc, GeminiQuotaExceeded)
                     else settings.AI_SERVICE_RETRY_SECONDS)
            until = timezone.now() + timedelta(seconds=delay)
            AIProviderCooldown.objects.get_or_create(provider=key, defaults={'available_at': until})
            AIProviderCooldown.objects.filter(pk=key, available_at__lt=until).update(available_at=until)
            retry_times.append(AIProviderCooldown.objects.get(pk=key).available_at)
    delay = max(1, int((min(retry_times) - timezone.now()).total_seconds()) + 1)
    raise GenerationQuotaExceeded('Generation providers are cooling down; retry scheduled.', delay=delay)
