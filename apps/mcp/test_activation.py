import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import (
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from apps.content.models import Course
from apps.quiz.models import ExamPaper, Question
from . import activation
from .models import Mutation, PracticeActivation, StaffSession


@override_settings(
    MCP_STAFF_ENABLED=True,
    MCP_ACTIVATION_ENABLED=True,
    MCP_PUBLIC_ORIGIN="https://testserver",
)
class ActivationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("activation-user")
        self.app = Application.objects.create(
            name="Test client",
            client_type="public",
            authorization_grant_type="authorization-code",
        )
        self.token = AccessToken.objects.create(
            user=self.user,
            application=self.app,
            token="activation-test-token",
            expires=timezone.now() + timedelta(minutes=15),
            scope="mcp:read mcp:activate",
            resource=["https://testserver/mcp-staff"],
        )
        self.course = Course.objects.create(code="TEST", name="Test course")
        self.paper = ExamPaper.objects.create(
            title="Draft quiz",
            exam_type="quiz",
            course=self.course,
            year=2026,
            duration_minutes=20,
            is_active=False,
        )
        self.question = Question.objects.create(
            exam_paper=self.paper,
            text="Which is correct?",
            option_a="Yes",
            option_b="No",
            correct_option="a",
            explanation="Test explanation",
            is_active=False,
        )
        self.session_id = None
        self.initialize()
        self.args = {"paper_ids": [self.paper.pk], "request_id": str(uuid.uuid4())}

    def post(
        self,
        message,
        token="activation-test-token",
        session=True,
        accept="application/json, text/event-stream",
    ):
        headers = {"HTTP_AUTHORIZATION": "Bearer " + token, "HTTP_ACCEPT": accept}
        if session and self.session_id:
            headers["HTTP_MCP_SESSION_ID"] = self.session_id
        return self.client.post(
            "/mcp-staff",
            json.dumps(message),
            content_type="application/json",
            secure=True,
            **headers,
        )

    def rpc(self, method, params=None, **kw):
        return self.post(
            {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}, **kw
        )

    def initialize(self, capabilities=None):
        r = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"elicitation": {}}
                if capabilities is None
                else capabilities,
            },
            session=False,
        )
        self.session_id = r.headers.get("Mcp-Session-Id")
        return r

    def request(self, args=None):
        return self.rpc(
            "tools/call",
            {"name": "request_practice_activation", "arguments": args or self.args},
        )

    def accept(self, item=None, content=None, action="accept", **kw):
        item = item or PracticeActivation.objects.latest("expires_at")
        return self.post(
            {
                "jsonrpc": "2.0",
                "id": str(item.pk),
                "result": {
                    "action": action,
                    "content": {"reviewed": True, "activate": True}
                    if content is None
                    else content,
                },
            },
            **kw,
        )

    def assert_inactive(self):
        self.paper.refresh_from_db()
        self.question.refresh_from_db()
        self.assertFalse(self.paper.is_active)
        self.assertFalse(self.question.is_active)
        self.assertFalse(
            Mutation.objects.filter(operation="activate_practice_papers").exists()
        )

    def test_form_round_trip_activates_only_after_user_response_and_audits(self):
        names = {t["name"] for t in self.rpc("tools/list").json()["result"]["tools"]}
        self.assertIn("request_practice_activation", names)
        response = self.request()
        self.assertTrue(response.streaming)
        stream = iter(response.streaming_content)
        event = next(stream).decode()
        payload = json.loads(event.split("data: ")[1])
        self.assertEqual(payload["method"], "elicitation/create")
        self.assertIn("Draft quiz", payload["params"]["message"])
        self.assertIn("Total: 1", payload["params"]["message"])
        self.assertFalse(
            payload["params"]["requestedSchema"]["properties"]["activate"]["default"]
        )
        self.assert_inactive()
        self.assertEqual(self.accept().status_code, 202)
        with patch("apps.mcp.activation.time.sleep"):
            final = b"".join(stream).decode()
        self.assertIn("activated", final)
        self.paper.refresh_from_db()
        self.question.refresh_from_db()
        self.assertTrue(self.paper.is_active)
        self.assertTrue(self.question.is_active)
        receipt = Mutation.objects.get(operation="activate_practice_papers")
        self.assertEqual(receipt.actor, self.user)
        self.assertEqual(receipt.result["question_count"], 1)
        self.assertEqual(self.accept().status_code, 202)
        self.assertEqual(Mutation.objects.count(), 1)
        retry = self.request()
        self.assertIn("activated", b"".join(retry.streaming_content).decode())

    def test_scope_permission_feature_and_capability_boundaries(self):
        self.initialize({})
        self.assertIsNone(self.session_id)
        self.assertIn("error", self.request().json())
        self.initialize()
        self.token.scope = "mcp:read"
        self.token.save()
        self.assertIn("error", self.request().json())
        self.token.scope = "mcp:read mcp:activate"
        self.token.save()
        self.user.is_superuser = False
        self.user.save()
        self.assertIn("error", self.request().json())
        self.user.is_superuser = True
        self.user.save()
        with override_settings(MCP_ACTIVATION_ENABLED=False):
            self.assertIn("error", self.request().json())
        self.assert_inactive()

    def test_agent_cannot_supply_confirmation_arguments_or_skip_stream_transport(self):
        self.assertTrue(
            self.request(self.args | {"approve": True}).json()["result"]["isError"]
        )
        self.assertIn(
            "error",
            self.rpc(
                "tools/call",
                {"name": "request_practice_activation", "arguments": self.args},
                accept="application/json",
            ).json(),
        )
        self.assertFalse(PracticeActivation.objects.exists())

    def test_decline_cancel_false_missing_and_numeric_confirmation_never_activate(self):
        for action, content in [
            ("decline", {}),
            ("cancel", {}),
            ("accept", {"reviewed": False, "activate": True}),
            ("accept", {"activate": True}),
            ("accept", {"reviewed": 1, "activate": 1}),
        ]:
            self.args["request_id"] = str(uuid.uuid4())
            self.request()
            self.assertEqual(
                self.accept(content=content, action=action).status_code, 202
            )
            self.assert_inactive()

    def test_stale_question_or_added_question_or_paper_settings_block_activation(self):
        for change in ["text", "duration", "new_question"]:
            self.args["request_id"] = str(uuid.uuid4())
            self.request()
            if change == "text":
                Question.objects.filter(pk=self.question.pk).update(
                    text="Changed question"
                )
            elif change == "duration":
                ExamPaper.objects.filter(pk=self.paper.pk).update(duration_minutes=30)
            else:
                Question.objects.create(
                    exam_paper=self.paper,
                    text="Another?",
                    option_a="A",
                    option_b="B",
                    correct_option="a",
                    is_active=False,
                )
            self.assertEqual(self.accept().status_code, 202)
            self.assertEqual(
                PracticeActivation.objects.latest("expires_at").status, "stale"
            )
            self.assert_inactive()

    def test_expiry_and_cancellation(self):
        self.request()
        item = PracticeActivation.objects.get()
        PracticeActivation.objects.filter(pk=item.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(self.accept(item).status_code, 202)
        item.refresh_from_db()
        self.assertEqual(item.status, "expired")
        self.assert_inactive()
        self.args["request_id"] = str(uuid.uuid4())
        self.request()
        self.post(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7},
            }
        )
        self.assertEqual(
            PracticeActivation.objects.latest("expires_at").status, "declined"
        )
        self.assert_inactive()

    def test_server_response_is_bound_to_actor_and_oauth_application_and_session(self):
        self.request()
        item = PracticeActivation.objects.get()
        other = get_user_model().objects.create_superuser("other")
        AccessToken.objects.create(
            user=other,
            application=self.app,
            token="other-token",
            expires=self.token.expires,
            scope=self.token.scope,
            resource=self.token.resource,
        )
        self.assertEqual(self.accept(item, token="other-token").status_code, 404)
        second = Application.objects.create(
            name="Other client",
            client_type="public",
            authorization_grant_type="authorization-code",
        )
        AccessToken.objects.create(
            user=self.user,
            application=second,
            token="other-app",
            expires=self.token.expires,
            scope=self.token.scope,
            resource=self.token.resource,
        )
        self.assertEqual(self.accept(item, token="other-app").status_code, 404)
        self.assertEqual(self.accept(item, session=False).status_code, 400)
        self.initialize()
        self.assertEqual(self.accept(item).status_code, 400)
        self.assert_inactive()

    def test_revoked_permissions_rechecked_and_audit_failure_rolls_back(self):
        self.request()
        self.user.is_superuser = False
        self.user.save()
        self.assertEqual(self.accept().status_code, 400)
        self.assert_inactive()
        self.user.is_superuser = True
        self.user.save()
        with patch(
            "apps.mcp.activation.Mutation.objects.create",
            side_effect=RuntimeError("audit unavailable"),
        ):
            self.assertEqual(self.accept().status_code, 500)
        self.assert_inactive()
        self.assertEqual(PracticeActivation.objects.get().status, "pending")

    def test_pending_retry_and_changed_request_and_global_limit(self):
        self.request()
        self.assertTrue(self.request().json()["result"]["isError"])
        self.assertTrue(
            self.request(self.args | {"paper_ids": [self.paper.pk + 99]}).json()[
                "result"
            ]["isError"]
        )
        self.args["request_id"] = str(uuid.uuid4())
        self.request()
        self.args["request_id"] = str(uuid.uuid4())
        self.assertTrue(self.request().json()["result"]["isError"])
        self.assertEqual(PracticeActivation.objects.count(), 2)
        self.assert_inactive()

    def test_empty_official_active_or_invalid_question_papers_blocked(self):
        for changes in [
            {"exam_type": "final"},
            {"is_active": True},
            {"duration_minutes": None},
        ]:
            ExamPaper.objects.filter(pk=self.paper.pk).update(**changes)
            self.assertTrue(self.request().json()["result"]["isError"])
            ExamPaper.objects.filter(pk=self.paper.pk).update(
                exam_type="quiz", is_active=False, duration_minutes=20
            )
        Question.objects.filter(pk=self.question.pk).update(correct_option="f")
        self.assertTrue(self.request().json()["result"]["isError"])
        self.assertFalse(PracticeActivation.objects.exists())

    def test_session_expiry_and_stream_expiry(self):
        response = self.request()
        item = PracticeActivation.objects.get()
        PracticeActivation.objects.filter(pk=item.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertIn("expired", b"".join(response.streaming_content).decode())
        self.assert_inactive()
        StaffSession.objects.filter(pk=self.session_id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(self.rpc("tools/list").status_code, 404)

    def test_changed_source_and_revoked_scope_block_confirmation(self):
        from apps.bot.models import QuestionExtraction

        source = QuestionExtraction.objects.create(
            exam_paper=self.paper,
            mode="generate",
            status="done",
            source_hash="test",
            version="test",
            source_text="Original source evidence",
        )
        self.question.source_extraction = source
        self.question.source_quote = "Original source evidence"
        self.question.save()
        self.request()
        source.source_text += " Updated material"
        source.save()
        self.assertEqual(self.accept().status_code, 202)
        self.assertEqual(PracticeActivation.objects.get().status, "stale")
        self.assert_inactive()
        self.args["request_id"] = str(uuid.uuid4())
        self.request()
        self.token.scope = "mcp:read"
        self.token.save()
        self.assertEqual(self.accept().status_code, 400)
        self.assert_inactive()

    def test_multiple_papers_remain_inactive_when_one_changes(self):
        other = ExamPaper.objects.create(
            title="Second quiz",
            exam_type="quiz",
            course=self.course,
            year=2026,
            duration_minutes=20,
            is_active=False,
        )
        question = Question.objects.create(
            exam_paper=other,
            text="Second question?",
            option_a="Yes",
            option_b="No",
            correct_option="a",
            is_active=False,
        )
        self.args["paper_ids"].append(other.pk)
        self.request()
        question.text = "Changed"
        question.save()
        self.assertEqual(self.accept().status_code, 202)
        self.assert_inactive()
        other.refresh_from_db()
        question.refresh_from_db()
        self.assertFalse(other.is_active)
        self.assertFalse(question.is_active)


@override_settings(MCP_ACTIVATION_ENABLED=True)
class ConcurrentActivationTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_client_replies_create_one_activation_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections

        user = get_user_model().objects.create_superuser("concurrent-activation")
        course = Course.objects.create(code="CONCURRENT", name="Concurrent course")
        paper = ExamPaper.objects.create(
            title="Quiz",
            exam_type="quiz",
            course=course,
            year=2026,
            duration_minutes=20,
            is_active=False,
        )
        Question.objects.create(
            exam_paper=paper,
            text="Question?",
            option_a="Yes",
            option_b="No",
            correct_option="a",
            is_active=False,
        )
        session = StaffSession.objects.create(
            actor=user, client_id="test", expires_at=timezone.now() + timedelta(hours=1)
        )
        item = activation.prepare(
            user,
            ["mcp:activate"],
            session,
            {"paper_ids": [paper.pk], "request_id": str(uuid.uuid4())},
            7,
        )

        def reply(_):
            close_old_connections()
            try:
                activation.answer(
                    user,
                    ["mcp:activate"],
                    session,
                    {
                        "id": str(item.pk),
                        "result": {
                            "action": "accept",
                            "content": {"reviewed": True, "activate": True},
                        },
                    },
                )
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(reply, range(2)))
        self.assertEqual(
            Mutation.objects.filter(operation="activate_practice_papers").count(), 1
        )
        paper.refresh_from_db()
        self.assertTrue(paper.is_active)
