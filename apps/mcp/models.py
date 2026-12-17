"""Durable mutation receipts and human publication approvals."""

import uuid
from django.conf import settings
from django.db import models


class Mutation(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    operation = models.CharField(max_length=60)
    request_id = models.UUIDField()
    argument_hash = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    channel = models.CharField(max_length=10, default="mcp", editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "operation", "request_id"],
                name="mcp_unique_mutation_request",
            )
        ]
        permissions = [
            ("publish_resource", "Approve MCP resource publication or rejection"),
            (
                "activate_practice_papers",
                "Activate practice papers after MCP user confirmation",
            ),
        ]


class PublicationApproval(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    resource = models.ForeignKey("content.Resource", on_delete=models.PROTECT)
    target_status = models.CharField(max_length=10)
    snapshot = models.JSONField()
    revision = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)


class StaffSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    client_id = models.CharField(max_length=255)
    expires_at = models.DateTimeField(db_index=True)


class PracticeActivation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(StaffSession, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    rpc_id = models.JSONField()
    argument_hash = models.CharField(max_length=64)
    snapshot = models.JSONField()
    revision = models.CharField(max_length=64)
    status = models.CharField(max_length=12, default="pending")
    result = models.JSONField(default=dict)
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["session", "request_id"], name="mcp_unique_activation_request"
            )
        ]
