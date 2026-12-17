"""Staff-only, bounded practice generation using the existing durable worker."""

import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse

from apps.bot.generation import queue_paper_generation
from apps.bot.models import QuestionExtraction
from apps.content.models import Course, Resource
from apps.quiz.models import Question
from .models import Mutation
from .mutations import digest, positive_id, snapshot
from .tools import ToolError

QUEUE_PERMISSIONS = (
    "content.view_resource",
    "content.view_course",
    "quiz.add_exampaper",
    "quiz.change_exampaper",
    "quiz.add_question",
    "bot.add_questionextraction",
)
READ_PERMISSIONS = (
    "bot.view_questionextraction",
    "quiz.view_question",
    "quiz.view_exampaper",
)
PROPERTIES = {
    "request_id": {"type": "string", "format": "uuid"},
    "course_code": {"type": "string"},
    "resource_id": {"type": "integer", "minimum": 1},
    "revision": {
        "type": "string",
        "description": "Revision from review_resource; protects source offsets from edits.",
    },
    "source_ranges": {
        "type": "array",
        "minItems": 1,
        "maxItems": 8,
        "items": {
            "type": "object",
            "properties": {
                "start": {"type": "integer", "minimum": 0},
                "end": {"type": "integer", "minimum": 1},
            },
            "required": ["start", "end"],
            "additionalProperties": False,
        },
    },
    "title": {"type": "string", "minLength": 1, "maxLength": 500},
    "exam_type": {"type": "string", "enum": ["quiz", "practice_exam"]},
    "year": {"type": "integer", "minimum": 1, "maximum": 9999},
    "duration_minutes": {"type": "integer", "minimum": 1, "maximum": 300},
    "access_level": {"type": "string", "enum": ["free", "premium"]},
    "count": {"type": "integer", "minimum": 1, "maximum": 30},
    "question_type": {
        "type": "string",
        "enum": [kind for kind, _ in Question.TYPE_CHOICES],
    },
    "difficulty": {
        "type": "string",
        "enum": [kind for kind, _ in Question.DIFFICULTY_CHOICES],
    },
    "focus": {"type": "string", "maxLength": 500},
}


def definitions(user, scopes):
    result = []
    if "mcp:generate" in scopes and user.has_perms(QUEUE_PERMISSIONS):
        result.append(
            {
                "name": "queue_practice_paper",
                "description": "Queue 1–30 AI draft questions from selected resource sections (at most 40,000 characters). May incur provider charges. One unfinished generation per course. Never activates papers or questions; a human must review.",
                "inputSchema": {
                    "type": "object",
                    "properties": PROPERTIES,
                    "required": list(PROPERTIES),
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                },
            }
        )
    if "mcp:read" in scopes and user.has_perms(READ_PERMISSIONS):
        result.append(
            {
                "name": "get_generation_job",
                "description": "Read your generation job progress, draft questions and human review link. Superusers can inspect all jobs. Never approves or activates.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"job_id": {"type": "integer", "minimum": 1}},
                    "required": ["job_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True},
            }
        )
    return result


def receipt(job):
    return {
        "job_id": job.pk,
        "paper_id": job.exam_paper_id,
        "review_url": settings.MCP_PUBLIC_ORIGIN
        + reverse("admin:quiz_exampaper_review_questions", args=[job.exam_paper_id]),
        "human_review_required": True,
    }


@transaction.atomic
def call(user, scopes, name, args):
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if (
        not user.is_active
        or not user.is_staff
        or name not in {tool["name"] for tool in definitions(user, scopes)}
    ):
        raise ToolError("Staff permission or OAuth scope is missing")
    if name == "get_generation_job":
        if set(args) != {"job_id"}:
            raise ToolError("Only job_id is accepted")
        jobs = QuestionExtraction.objects.filter(mode="generate").select_related(
            "exam_paper"
        )
        if not user.is_superuser:
            jobs = jobs.filter(requested_by=user)
        job = jobs.filter(pk=positive_id(args, "job_id")).first()
        if not job:
            raise ToolError("Generation job not found")
        result = (
            receipt(job) if job.exam_paper_id else {"job_id": job.pk, "paper_id": None}
        )
        questions = list(
            job.draft_questions.order_by("pk").values(
                "id",
                "text",
                "question_type",
                "option_a",
                "option_b",
                "option_c",
                "option_d",
                "option_e",
                "option_f",
                "correct_option",
                "explanation",
                "source_quote",
                "difficulty",
                "is_active",
            )[:30]
        )
        return {
            **result,
            "status": job.status,
            "requested_count": job.generation_settings.get("count"),
            "saved_count": job.draft_questions.count(),
            "provider_calls": job.provider_calls,
            "completed_batches": len(job.chunks),
            "next_attempt_at": job.next_attempt_at.isoformat(),
            "paper_active": job.exam_paper.is_active if job.exam_paper_id else None,
            "needs_admin_attention": job.status == "failed",
            "questions": questions,
        }
    if set(args) != set(PROPERTIES):
        raise ToolError("Provide exactly the documented arguments")
    try:
        key = uuid.UUID(str(args["request_id"]))
    except (TypeError, ValueError):
        raise ToolError("request_id must be a UUID") from None
    argument_hash = digest(args)
    previous = Mutation.objects.filter(
        actor=user, operation=name, request_id=key
    ).first()
    if previous:
        if previous.argument_hash != argument_hash:
            raise ToolError("request_id was already used with different arguments")
        return previous.result
    for field, low, high in [
        ("year", 1, 9999),
        ("duration_minutes", 1, 300),
        ("count", 1, 30),
    ]:
        if type(args[field]) is not int or not low <= args[field] <= high:
            raise ToolError(f"{field} must be an integer from {low} to {high}")
    for field in ("exam_type", "access_level", "question_type", "difficulty"):
        if args[field] not in PROPERTIES[field]["enum"]:
            raise ToolError(f"Invalid {field}")
    if (
        not isinstance(args["title"], str)
        or not args["title"].strip()
        or len(args["title"]) > 500
    ):
        raise ToolError("title must contain 1–500 characters")
    if not isinstance(args["focus"], str) or len(args["focus"]) > 500:
        raise ToolError("focus must be at most 500 characters")
    if not isinstance(args["course_code"], str):
        raise ToolError("course_code must be a string")
    course = (
        Course.objects.select_for_update()
        .filter(code=args["course_code"], is_active=True)
        .first()
    )
    if not course:
        raise ToolError("Active course not found")
    resource = (
        Resource.objects.select_for_update()
        .filter(pk=positive_id(args, "resource_id"), status="published", courses=course)
        .first()
    )
    if not resource:
        raise ToolError("Choose a published resource belonging to this course")
    if args["revision"] != digest(snapshot(resource)):
        raise ToolError("Source changed; read its text and review_resource again")
    if QuestionExtraction.objects.filter(
        mode="generate", exam_paper__course=course, status__in=["pending", "processing"]
    ).exists():
        raise ToolError(
            "This course already has unfinished generation. Wait and review it before queuing another paper."
        )
    if QuestionExtraction.objects.filter(submission_token=key).exists():
        raise ToolError("request_id is already used by another AI job")
    try:
        job, _ = queue_paper_generation(
            requested_by=user,
            resource=resource,
            submission_token=key,
            source_ranges=args["source_ranges"],
            paper_values={
                **{
                    k: args[k]
                    for k in (
                        "title",
                        "exam_type",
                        "year",
                        "duration_minutes",
                        "access_level",
                    )
                },
                "course": course,
                "source_resource": resource,
            },
            generation_settings={
                k: args[k] for k in ("count", "question_type", "difficulty", "focus")
            },
        )
    except (ValueError, ValidationError) as exc:
        raise ToolError(str(exc)) from None
    result = receipt(job) | {"requested_count": args["count"], "status": job.status}
    Mutation.objects.create(
        actor=user,
        operation=name,
        request_id=key,
        argument_hash=argument_hash,
        result=result,
        after={
            "job_id": job.pk,
            "source_hash": job.source_hash,
            "paper_id": job.exam_paper_id,
        },
    )
    return result
