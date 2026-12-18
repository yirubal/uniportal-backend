import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from apps.bot.models import QuestionExtraction
from apps.bot.test_generation import SOURCE, rows
from apps.bot.worker import claim_work, process_claimed_work
from apps.content.models import Course, Resource
from apps.quiz.models import ExamPaper, Question
from .generation import call
from .models import Mutation
from .mutations import digest, snapshot
from .tools import ToolError


@override_settings(MCP_STAFF_ENABLED=True, MCP_PUBLIC_ORIGIN="https://testserver")
class GenerationToolsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("generator")
        self.course = Course.objects.create(code="COMP", name="Computing")
        self.resource = Resource.objects.create(
            title="Course notes", extracted_text=SOURCE, status="published"
        )
        self.resource.courses.add(self.course)
        self.scopes = {"mcp:read", "mcp:generate"}
        self.args = dict(
            request_id=str(uuid4()),
            course_code="COMP",
            resource_id=self.resource.pk,
            revision=digest(snapshot(self.resource)),
            source_ranges=[{"start": 0, "end": len(SOURCE)}],
            title="Practice exam A",
            exam_type="practice_exam",
            year=2026,
            duration_minutes=45,
            access_level="free",
            count=1,
            question_type="mcq",
            difficulty="medium",
            focus="Leadership",
        )
        self.app = Application.objects.create(
            name="Generator",
            client_type="public",
            authorization_grant_type="authorization-code",
        )
        self.token = AccessToken.objects.create(
            application=self.app,
            user=self.user,
            token="generation-test-token",
            expires=timezone.now() + timedelta(minutes=10),
            scope="mcp:read mcp:generate",
            resource=["https://testserver/mcp-staff"],
        )

    def queue(self, **changes):
        return call(self.user, self.scopes, "queue_practice_paper", self.args | changes)

    def rpc(self, name, args, path="/mcp-staff", token="generation-test-token"):
        return self.client.post(
            path,
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer " + token,
            secure=True,
        ).json()

    def process(self, output):
        with patch(
            "apps.bot.generation._request_question_json", return_value=output
        ) as provider:
            process_claimed_work("ai", *claim_work("ai"))
            return provider

    def test_oauth_queue_retry_and_status_keep_everything_inactive(self):
        with patch("apps.bot.generation._request_question_json") as provider:
            response = self.rpc("queue_practice_paper", self.args)["result"]
            self.assertFalse(response["isError"])
            first = json.loads(response["content"][0]["text"])
            second = self.queue()
            self.assertEqual(first, second)
            provider.assert_not_called()
        self.assertEqual(Mutation.objects.get().actor_id, self.user.pk)
        self.assertEqual(ExamPaper.objects.count(), 1)
        self.assertEqual(QuestionExtraction.objects.count(), 1)
        self.assertEqual(ExamPaper.objects.get().source_resource_id, self.resource.pk)
        self.process(rows())
        status = call(
            self.user, self.scopes, "get_generation_job", {"job_id": first["job_id"]}
        )
        self.assertEqual(status["status"], "processed")
        self.assertEqual(status["saved_count"], 1)
        self.assertFalse(status["paper_active"])
        self.assertFalse(status["questions"][0]["is_active"])
        self.assertEqual(
            status["questions"][0]["source_quote"], rows()[0]["source_quote"]
        )
        self.assertIn("/review-questions/", status["review_url"])

    def test_missing_scope_permissions_inactive_actor_and_legacy_denied(self):
        for scopes in ({"mcp:read"}, {"mcp:prepare"}, set()):
            with self.assertRaises(ToolError):
                call(self.user, scopes, "queue_practice_paper", self.args)
        self.token.scope = "mcp:read mcp:prepare"
        self.token.save()
        self.assertIn("error", self.rpc("queue_practice_paper", self.args))
        self.user.is_superuser = False
        self.user.save()
        with self.assertRaises(ToolError):
            self.queue()
        self.user.is_superuser = True
        self.user.is_active = False
        self.user.save()
        with self.assertRaises(ToolError):
            self.queue()
        with override_settings(MCP_TOKEN="x" * 48):
            self.assertIn(
                "error",
                self.rpc(
                    "queue_practice_paper",
                    self.args,
                    path="/mcp/bearer/",
                    token="x" * 48,
                ),
            )
        self.assertFalse(QuestionExtraction.objects.exists())

    def test_changed_retry_arguments_and_other_job_uuid_rejected(self):
        self.queue()
        with self.assertRaisesMessage(ToolError, "different arguments"):
            self.queue(count=2)
        self.assertEqual(QuestionExtraction.objects.count(), 1)

    def test_invalid_inputs_and_source_bounds_are_atomic(self):
        for changes in (
            {"count": True},
            {"count": 31},
            {"duration_minutes": 0},
            {"exam_type": "final"},
            {"source_ranges": []},
            {"source_ranges": [{"start": 0, "end": len(SOURCE) + 1}]},
            {"source_ranges": [{"start": 20, "end": 80}, {"start": 50, "end": 90}]},
            {"source_ranges": [{"start": True, "end": 80}]},
            {"source_ranges": [{"start": 0, "end": 10}]},
            {"request_id": "bad"},
            {"revision": "stale"},
            {"title": ""},
            {"course_code": ["COMP"]},
            {"focus": "a" * 501},
            {"is_active": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ToolError):
                self.queue(**changes)
        self.assertFalse(ExamPaper.objects.exists())
        self.assertFalse(Mutation.objects.exists())

    def test_wrong_course_unpublished_source_and_oversized_selection_denied(self):
        self.resource.courses.clear()
        with self.assertRaises(ToolError):
            self.queue()
        self.resource.courses.add(self.course)
        self.resource.status = "pending"
        self.resource.save()
        with self.assertRaises(ToolError):
            self.queue(revision=digest(snapshot(self.resource)))
        self.resource.status = "published"
        self.resource.extracted_text = SOURCE * 1000
        self.resource.save()
        with self.assertRaises(ToolError):
            self.queue(
                revision=digest(snapshot(self.resource)),
                source_ranges=[{"start": 0, "end": 40001}],
            )
        result = self.queue(
            revision=digest(snapshot(self.resource)),
            source_ranges=[{"start": 0, "end": len(SOURCE)}],
        )
        self.assertEqual(
            QuestionExtraction.objects.get(pk=result["job_id"]).source_text,
            SOURCE.strip(),
        )

    def test_one_unfinished_job_per_course_then_sequential_variations(self):
        self.queue()
        with self.assertRaisesMessage(ToolError, "unfinished"):
            self.queue(request_id=str(uuid4()))
        self.process(rows())
        self.queue(request_id=str(uuid4()), title="Practice exam B")
        provider = self.process(rows(start=1))
        self.assertIn(rows()[0]["question"], provider.call_args.args[1])
        self.assertEqual(Question.objects.count(), 2)
        self.assertEqual(ExamPaper.objects.filter(exam_type="practice_exam").count(), 2)

    def test_existing_course_question_is_rejected_even_if_added_during_provider_call(
        self,
    ):
        first = self.queue()
        duplicate = rows()[0]

        def output(*args):
            other = ExamPaper.objects.create(
                title="Other paper", course=self.course, exam_type="quiz", year=2026
            )
            Question.objects.create(
                text=duplicate["question"].upper() + "!!!",
                exam_paper=other,
                is_active=False,
            )
            return rows()

        with patch("apps.bot.generation._request_question_json", side_effect=output):
            process_claimed_work("ai", *claim_work("ai"))
        job = QuestionExtraction.objects.get(pk=first["job_id"])
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.draft_questions.count(), 0)

    def test_job_read_requires_permissions_and_ownership_and_hides_raw_errors(self):
        result = self.queue()
        other = get_user_model().objects.create_user("other", is_staff=True)
        with self.assertRaises(ToolError):
            call(other, self.scopes, "get_generation_job", {"job_id": result["job_id"]})
        other.user_permissions.add(
            *Permission.objects.filter(
                codename__in=[
                    "view_questionextraction",
                    "view_question",
                    "view_exampaper",
                ]
            )
        )
        with self.assertRaises(ToolError):
            call(other, self.scopes, "get_generation_job", {"job_id": result["job_id"]})
        QuestionExtraction.objects.filter(pk=result["job_id"]).update(
            status="failed", error_message="private provider details"
        )
        value = call(
            self.user, self.scopes, "get_generation_job", {"job_id": result["job_id"]}
        )
        self.assertTrue(value["needs_admin_attention"])
        self.assertNotIn("private provider details", json.dumps(value))

    def test_approved_pilot_queues_four_papers_with_100_distinct_drafts(self):
        start = 0
        for index, count in enumerate([20, 20, 30, 30]):
            result = self.queue(
                request_id=str(uuid4()),
                title=f"Pilot {index + 1}",
                count=count,
                exam_type="quiz" if index < 2 else "practice_exam",
            )
            batches = [
                rows(10, start=offset) for offset in range(start, start + count, 10)
            ]
            with patch(
                "apps.bot.generation._request_question_json", side_effect=batches
            ):
                process_claimed_work("ai", *claim_work("ai"))
            job = QuestionExtraction.objects.get(pk=result["job_id"])
            self.assertEqual(job.status, "processed")
            self.assertEqual(job.draft_questions.count(), count)
            start += count
        self.assertEqual(Question.objects.count(), 100)
        self.assertFalse(Question.objects.filter(is_active=True).exists())
        self.assertFalse(ExamPaper.objects.filter(is_active=True).exists())
        self.assertEqual(
            sum(QuestionExtraction.objects.values_list("provider_calls", flat=True)), 10
        )


from concurrent.futures import ThreadPoolExecutor
from django.db import close_old_connections
from django.test import TransactionTestCase, skipUnlessDBFeature


class ConcurrentGenerationTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_same_request_queues_one_job_and_receipt(self):
        user = get_user_model().objects.create_superuser("concurrent-generator")
        course = Course.objects.create(code="CON", name="Concurrent course")
        resource = Resource.objects.create(
            title="Notes", extracted_text=SOURCE, status="published"
        )
        resource.courses.add(course)
        args = dict(
            request_id=str(uuid4()),
            course_code=course.code,
            resource_id=resource.pk,
            revision=digest(snapshot(resource)),
            source_ranges=[{"start": 0, "end": len(SOURCE)}],
            title="Practice A",
            exam_type="practice_exam",
            year=2026,
            duration_minutes=30,
            access_level="free",
            count=1,
            question_type="mcq",
            difficulty="medium",
            focus="",
        )

        def execute(_):
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=user.pk)
                return call(actor, {"mcp:generate"}, "queue_practice_paper", args)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(execute, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(QuestionExtraction.objects.count(), 1)
        self.assertEqual(ExamPaper.objects.count(), 1)
        self.assertEqual(Mutation.objects.count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_completion_cannot_save_duplicate_course_questions(self):
        from apps.bot.ai_tasks import _save_draft_questions
        from apps.bot.generation import (
            _validate_generated_questions,
            queue_paper_generation,
        )

        user = get_user_model().objects.create_superuser("concurrent-completion")
        course = Course.objects.create(code="SAVE", name="Concurrent saves")
        resource = Resource.objects.create(title="Notes", extracted_text=SOURCE)
        options = {"count": 1, "question_type": "mcq", "difficulty": "medium"}
        jobs = []
        for index in range(2):
            job, _ = queue_paper_generation(
                requested_by=user,
                resource=resource,
                submission_token=uuid4(),
                paper_values={
                    "title": f"Practice {index}",
                    "course": course,
                    "exam_type": "quiz",
                    "year": 2026,
                },
                generation_settings=options,
            )
            job.status, job.claim_token = "processing", uuid4()
            job.save()
            jobs.append(job)

        def execute(job):
            close_old_connections()
            try:
                _save_draft_questions(
                    job, _validate_generated_questions(rows(), SOURCE, 1, options)
                )
                return True
            except ValueError as exc:
                self.assertIn("repeats an existing course question", str(exc))
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(execute, jobs))
        self.assertEqual(sum(results), 1)
        self.assertEqual(Question.objects.count(), 1)
