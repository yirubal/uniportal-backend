import json
import uuid
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import Application, AccessToken
from apps.content.models import Resource, FileInbox, Course
from .models import Mutation, PublicationApproval
from .mutations import mutate, snapshot, digest
from .tools import ToolError


@override_settings(MCP_STAFF_ENABLED=True, MCP_PUBLIC_ORIGIN="https://testserver")
class StaffTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "staff", password="test-only-password", email="staff@example.test"
        )
        self.course = Course.objects.create(code="CS101", name="Programming")
        self.inbox = FileInbox.objects.create(
            file="inbox/example.pdf",
            original_filename="example.pdf",
            telegram_message_id=123,
            posted_date=timezone.now(),
            extracted_text="Stored example text",
        )
        self.app = Application.objects.create(
            name="Test MCP",
            user=self.user,
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://client.example/callback",
        )
        self.token = AccessToken.objects.create(
            user=self.user,
            application=self.app,
            token="test-oauth-token",
            expires=timezone.now() + timedelta(minutes=10),
            scope="mcp:read mcp:prepare mcp:publish",
            resource=["https://testserver/mcp-staff"],
        )
        self.scopes = {"mcp:read", "mcp:prepare", "mcp:publish"}
        self.args = {
            "request_id": str(uuid.uuid4()),
            "inbox_id": self.inbox.pk,
            "title": "Programming notes",
            "course_codes": ["CS101"],
            "file_type": "lecture_note",
            "access_level": "free",
        }

    def rpc(self, name, args=None, token="test-oauth-token", path="/mcp-staff"):
        return self.client.post(
            path,
            json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": name, "params": args or {}}
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer " + token,
            secure=True,
        )

    def prepare(self):
        return mutate(self.user, self.scopes, "prepare_resource", self.args)

    def approval(self):
        result = self.prepare()
        return mutate(
            self.user,
            self.scopes,
            "request_resource_status",
            {
                "request_id": str(uuid.uuid4()),
                "resource_id": result["resource"]["id"],
                "revision": result["revision"],
                "status": "published",
            },
        )

    def test_staff_tools_and_both_routes(self):
        for path in ("/mcp-staff", "/mcp-staff/"):
            response = self.rpc("tools/list", path=path)
            self.assertEqual(response.status_code, 200)
            names = {t["name"] for t in response.json()["result"]["tools"]}
            self.assertIn("prepare_resource", names)
            self.assertIn("request_resource_status", names)

    def test_missing_wrong_expired_audience_and_revoked_tokens(self):
        self.assertEqual(self.rpc("ping", token="wrong").status_code, 401)
        self.assertIn(
            "resource_metadata", self.rpc("ping", token="wrong")["WWW-Authenticate"]
        )
        for changes in (
            {"expires": timezone.now() - timedelta(seconds=1)},
            {"resource": []},
            {"resource": ["https://other.example/mcp"]},
        ):
            AccessToken.objects.filter(pk=self.token.pk).update(**changes)
            self.assertEqual(self.rpc("ping").status_code, 401)
            self.token.save()
        self.token.delete()
        self.assertEqual(self.rpc("ping").status_code, 401)

    def test_nonstaff_and_inactive_denied(self):
        for changes in ({"is_staff": False}, {"is_active": False}):
            get_user_model().objects.filter(pk=self.user.pk).update(**changes)
            self.assertIn(self.rpc("ping").status_code, (401, 403))
            self.user.save()

    def test_scope_and_permissions_checked_on_calls(self):
        self.token.scope = "mcp:read"
        self.token.save()
        result = self.rpc(
            "tools/call", {"name": "prepare_resource", "arguments": self.args}
        ).json()
        self.assertIn("error", result)
        self.user.is_superuser = False
        self.user.save()
        with self.assertRaises(ToolError):
            self.prepare()
        self.assertFalse(Resource.objects.exists())

    def test_prepare_pending_idempotent_and_attributed(self):
        result = self.prepare()
        self.assertEqual(result, self.prepare())
        self.assertEqual(Resource.objects.count(), 1)
        obj = Resource.objects.get()
        self.assertEqual(obj.status, "pending")
        self.assertEqual(obj.file.name, self.inbox.file.name)
        self.assertEqual(obj.extracted_text, self.inbox.extracted_text)
        self.assertEqual(Mutation.objects.get().actor, self.user)
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.assigned_resource, obj)
        self.args["title"] = "Changed"
        with self.assertRaises(ToolError):
            self.prepare()

    def test_invalid_courses_rollback_and_other_request_does_not_duplicate(self):
        self.args["course_codes"] = ["MISSING"]
        with self.assertRaises(ToolError):
            self.prepare()
        self.assertFalse(Resource.objects.exists())
        self.assertFalse(Mutation.objects.exists())
        self.args["course_codes"] = ["CS101"]
        self.prepare()
        self.args["request_id"] = str(uuid.uuid4())
        with self.assertRaises(ToolError):
            self.prepare()
        self.assertEqual(Resource.objects.count(), 1)

    def test_assignment_revision_and_pending_only(self):
        result = self.prepare()
        args = {
            "request_id": str(uuid.uuid4()),
            "resource_id": result["resource"]["id"],
            "revision": "wrong",
            "course_codes": ["CS101"],
        }
        with self.assertRaises(ToolError):
            mutate(self.user, self.scopes, "assign_resource", args)
        args["revision"] = result["revision"]
        updated = mutate(self.user, self.scopes, "assign_resource", args)
        self.assertNotEqual(updated["revision"], result["revision"])
        Resource.objects.update(status="published")
        args["request_id"] = str(uuid.uuid4())
        args["revision"] = updated["revision"]
        with self.assertRaises(ToolError):
            mutate(self.user, self.scopes, "assign_resource", args)

    def test_publication_requires_session_csrf_and_explicit_human_action(self):
        result = self.approval()
        path = result["approval_path"]
        self.assertEqual(Resource.objects.get().status, "pending")
        self.assertEqual(self.client.get(path).status_code, 302)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(
            csrf_client.post(path, {"decision": "approve"}).status_code, 403
        )
        response = csrf_client.get(path)
        self.assertEqual(response.status_code, 200)
        csrf_token = csrf_client.cookies["csrftoken"].value
        response = csrf_client.post(
            path, {"decision": "approve", "csrfmiddlewaretoken": csrf_token}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Resource.objects.get().status, "published")
        self.assertEqual(
            csrf_client.post(
                path, {"decision": "approve", "csrfmiddlewaretoken": csrf_token}
            ).status_code,
            409,
        )
        self.assertEqual(
            Mutation.objects.filter(operation="approve_resource_status").count(), 1
        )

    def test_stale_expired_other_actor_and_revoked_permission_approvals(self):
        result = self.approval()
        path = result["approval_path"]
        self.client.force_login(self.user)
        Resource.objects.update(title="Changed externally")
        self.assertEqual(
            self.client.post(path, {"decision": "approve"}).status_code, 409
        )
        self.assertEqual(Resource.objects.get().status, "pending")
        other = get_user_model().objects.create_superuser(
            "other", email="other@example.test", password="test-only"
        )
        self.client.force_login(other)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_login(self.user)
        self.user.is_superuser = False
        self.user.save()
        self.assertEqual(self.client.get(path).status_code, 403)

    @override_settings(MCP_TOKEN="x" * 64)
    def test_legacy_token_cannot_write(self):
        response = self.rpc(
            "tools/call",
            {"name": "prepare_resource", "arguments": self.args},
            path="/mcp/" + "x" * 64,
        )
        self.assertIn("error", response.json())
        self.assertFalse(Resource.objects.exists())

    def test_oauth_discovery_and_nonstaff_authorization(self):
        metadata = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(
            metadata["grant_types_supported"], ["authorization_code", "refresh_token"]
        )
        self.user.is_staff = False
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/mcp-oauth/authorize/").status_code, 403)

    @override_settings(MCP_STAFF_ENABLED=False)
    def test_disabled_by_default(self):
        self.assertEqual(self.rpc("ping").status_code, 404)
        self.assertEqual(
            self.client.get("/.well-known/oauth-authorization-server").status_code, 404
        )

    def test_real_authorization_code_pkce_and_revocation(self):
        import base64, hashlib
        from urllib.parse import urlsplit, parse_qs

        verifier = "v" * 64
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        self.app.redirect_uris = "http://127.0.0.1:43210/callback"
        self.app.save()
        self.client.force_login(self.user)
        params = {
            "client_id": self.app.client_id,
            "response_type": "code",
            "redirect_uri": "http://127.0.0.1:43210/callback",
            "scope": "mcp:read mcp:prepare",
            "state": "state-for-test",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "https://testserver/mcp-staff",
        }
        response = self.client.get("/mcp-oauth/authorize/", params, secure=True)
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        data = {
            name: form[name].value()
            for name in form.fields
            if form[name].value() is not None
        }
        data["allow"] = "Authorize"
        response = self.client.post("/mcp-oauth/authorize/", data, secure=True)
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(query["state"], ["state-for-test"])
        code = query["code"][0]
        request = {
            "grant_type": "authorization_code",
            "client_id": self.app.client_id,
            "code": code,
            "redirect_uri": "http://127.0.0.1:43210/callback",
            "code_verifier": verifier,
            "resource": "https://testserver/mcp-staff",
        }
        from urllib.parse import urlencode

        response = self.client.post(
            "/mcp-oauth/token/",
            urlencode(request),
            content_type="application/x-www-form-urlencoded",
            secure=True,
        )
        self.assertEqual(response.status_code, 200, response.content)
        issued = response.json()["access_token"]
        self.assertEqual(self.rpc("ping", token=issued).status_code, 200)
        response = self.client.post(
            "/mcp-oauth/token/",
            urlencode(request),
            content_type="application/x-www-form-urlencoded",
            secure=True,
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/mcp-oauth/revoke/",
            urlencode({"token": issued, "client_id": self.app.client_id}),
            content_type="application/x-www-form-urlencoded",
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rpc("ping", token=issued).status_code, 401)

    def test_dynamic_client_registration(self):
        response = self.client.post(
            "/mcp-oauth/register/",
            json.dumps(
                {
                    "client_name": "Staff test",
                    "redirect_uris": ["https://client.example/callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                }
            ),
            content_type="application/json",
            secure=True,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["client_id"])

    def test_native_registration_only_allows_loopback_http(self):
        for uri, expected in [
            ("http://127.0.0.1:43210/callback", 201),
            ("http://remote.example/callback", 400),
        ]:
            response = self.client.post(
                "/mcp-oauth/register/",
                json.dumps(
                    {
                        "client_name": "Doxa-like client",
                        "redirect_uris": [uri],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                    }
                ),
                content_type="application/json",
                secure=True,
            )
            self.assertEqual(response.status_code, expected, response.content)

    def test_missing_pkce_and_unregistered_redirect_rejected(self):
        self.client.force_login(self.user)
        params = {
            "client_id": self.app.client_id,
            "response_type": "code",
            "redirect_uri": "https://client.example/callback",
            "scope": "mcp:read",
        }
        response = self.client.get("/mcp-oauth/authorize/", params, secure=True)
        self.assertNotEqual(response.status_code, 200)
        params["redirect_uri"] = "https://attacker.example/callback"
        response = self.client.get("/mcp-oauth/authorize/", params, secure=True)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Location", response)

    def test_audit_failure_rolls_back_preparation(self):
        from unittest.mock import patch

        with patch(
            "apps.mcp.mutations.Mutation.objects.create",
            side_effect=RuntimeError("audit unavailable"),
        ):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertFalse(Resource.objects.exists())
        self.inbox.refresh_from_db()
        self.assertIsNone(self.inbox.assigned_resource_id)

    def test_expired_approval_rejected(self):
        result = self.approval()
        self.client.force_login(self.user)
        PublicationApproval.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(
            self.client.post(
                result["approval_path"], {"decision": "approve"}
            ).status_code,
            409,
        )
        self.assertEqual(Resource.objects.get().status, "pending")


from concurrent.futures import ThreadPoolExecutor
from django.db import close_old_connections
from django.test import TransactionTestCase, skipUnlessDBFeature


class ConcurrentMutationTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_retries_create_one_resource_and_receipt(self):
        user = get_user_model().objects.create_superuser(
            "concurrent", email="c@example.test", password=None
        )
        Course.objects.create(code="CS101", name="Programming")
        inbox = FileInbox.objects.create(
            file="inbox/example.pdf",
            original_filename="example.pdf",
            telegram_message_id=123,
            posted_date=timezone.now(),
        )
        args = {
            "request_id": str(uuid.uuid4()),
            "inbox_id": inbox.pk,
            "title": "Notes",
            "course_codes": ["CS101"],
            "file_type": "lecture_note",
            "access_level": "free",
        }

        def execute(_):
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=user.pk)
                return mutate(actor, {"mcp:prepare"}, "prepare_resource", args)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(execute, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(Resource.objects.count(), 1)
        self.assertEqual(Mutation.objects.count(), 1)
