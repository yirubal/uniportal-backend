"""Transactional, permission-checked resource preparation. Never publishes directly."""

import hashlib
import json
import uuid
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from apps.content.models import Course, FileInbox, Resource
from apps.content.services import copy_inbox_file_to_resource
from .models import Mutation, PublicationApproval
from .tools import ToolError

PERMISSIONS = {
    "prepare_resource": ("content.add_resource", "content.change_fileinbox"),
    "assign_resource": ("content.change_resource",),
    "request_resource_status": ("content.change_resource", "mcp.publish_resource"),
}
SCOPES = {
    "prepare_resource": "mcp:prepare",
    "assign_resource": "mcp:prepare",
    "request_resource_status": "mcp:publish",
}


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(resource):
    return {
        "id": resource.pk,
        "title": resource.title,
        "status": resource.status,
        "file_type": resource.file_type,
        "access_level": resource.access_level,
        "course_codes": sorted(resource.courses.values_list("code", flat=True)),
        "updated_at": resource.updated_at.isoformat(),
        "content_hash": digest(
            {"file": resource.file.name, "text": resource.extracted_text}
        ),
    }


def allowed(user, operation, scopes):
    return (
        user.is_active
        and user.is_staff
        and SCOPES[operation] in scopes
        and user.has_perms(PERMISSIONS[operation])
    )


def courses(values):
    if (
        not isinstance(values, list)
        or not values
        or len(values) > 50
        or any(not isinstance(v, str) for v in values)
    ):
        raise ToolError("course_codes must be a nonempty list of at most 50 codes")
    found = list(Course.objects.filter(code__in=values, is_active=True))
    if {c.code for c in found} != set(values):
        raise ToolError("Unknown or inactive course code")
    return found


def positive_id(args, key):
    v = args.get(key)
    if type(v) is not int or v < 1:
        raise ToolError(f"{key} must be a positive integer")
    return v


@transaction.atomic
def mutate(user, scopes, operation, args):
    # Serialize this actor's requests, including retries of the same request ID.
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if not allowed(user, operation, scopes):
        raise ToolError("Staff permission or OAuth scope is missing")
    fields = {
        "prepare_resource": {
            "inbox_id",
            "title",
            "file_type",
            "access_level",
            "course_codes",
        },
        "assign_resource": {"resource_id", "revision", "course_codes"},
        "request_resource_status": {"resource_id", "revision", "status"},
    }[operation]
    if set(args) != fields | {"request_id"}:
        raise ToolError("Provide exactly the documented arguments including request_id")
    try:
        key = uuid.UUID(str(args["request_id"]))
    except (ValueError, TypeError):
        raise ToolError("request_id must be a UUID")
    argument_hash = digest(args)
    old = Mutation.objects.filter(
        actor=user, operation=operation, request_id=key
    ).first()
    if old:
        if old.argument_hash != argument_hash:
            raise ToolError("request_id was already used with different arguments")
        return old.result
    before = {}
    if operation == "prepare_resource":
        inbox = (
            FileInbox.objects.select_for_update()
            .filter(pk=positive_id(args, "inbox_id"))
            .first()
        )
        if not inbox or not inbox.file:
            raise ToolError("Inbox file not found")
        if (
            inbox.assigned_resource_id
            or inbox.processing_status == FileInbox.STATUS_PROCESSING
        ):
            raise ToolError("Inbox item is already assigned or currently processing")
        title = args["title"]
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            raise ToolError("title must contain 1–500 characters")
        if args["file_type"] not in dict(Resource.TYPE_CHOICES) or args[
            "access_level"
        ] not in dict(Resource.ACCESS_CHOICES):
            raise ToolError("Invalid file_type or access_level")
        selected = courses(args["course_codes"])
        resource = Resource(
            title=title.strip(),
            file_type=args["file_type"],
            access_level=args["access_level"],
            status=Resource.STATUS_PENDING,
            extracted_text=inbox.extracted_text,
            original_caption=inbox.telegram_caption,
            telegram_message_id=inbox.telegram_message_id,
        )
        copy_inbox_file_to_resource(inbox, resource)
        resource.save()
        resource.courses.set(selected)
        inbox.assigned_resource = resource
        inbox.save(update_fields=["assigned_resource"])
    else:
        resource = (
            Resource.objects.select_for_update()
            .filter(pk=positive_id(args, "resource_id"))
            .first()
        )
        if not resource:
            raise ToolError("Resource not found")
        before = snapshot(resource)
        if resource.status != Resource.STATUS_PENDING:
            raise ToolError(
                "Only pending resources can be changed through this workflow"
            )
        if args["revision"] != digest(before):
            raise ToolError(
                "Resource changed; refresh its review details before retrying"
            )
        if operation == "assign_resource":
            resource.courses.set(courses(args["course_codes"]))
            resource.save(update_fields=["updated_at"])
        else:
            if args["status"] not in ("published", "rejected"):
                raise ToolError("status must be published or rejected")
            approval = PublicationApproval.objects.create(
                actor=user,
                resource=resource,
                snapshot=before,
                revision=digest(before),
                target_status=args["status"],
                expires_at=timezone.now() + timedelta(minutes=15),
            )
    after = snapshot(resource)
    result = {"resource": after, "revision": digest(after)}
    if operation == "request_resource_status":
        result.update(
            approval_path=f"/mcp-review/{approval.pk}/", approval_required=True
        )
    Mutation.objects.create(
        actor=user,
        operation=operation,
        request_id=key,
        argument_hash=argument_hash,
        before=before,
        after=after,
        result=result,
    )
    return result
