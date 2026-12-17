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
            ("publish_resource", "Approve MCP resource publication or rejection")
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
