"""Activation requires a human elicitation response from the authenticated client."""

import json
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.http import StreamingHttpResponse
from django.utils import timezone

from apps.bot.models import QuestionExtraction
from apps.content.models import Course
from apps.quiz.models import Chapter, ExamPaper, Question
from apps.quiz.review import quality_flags, question_fingerprint
from .models import Mutation, PracticeActivation, StaffSession
from .mutations import digest
from .tools import ToolError

PERMISSIONS = (
    "mcp.activate_practice_papers",
    "quiz.view_exampaper",
    "quiz.view_question",
    "quiz.change_exampaper",
    "quiz.change_question",
)
TTL_SECONDS = 120


def allowed(user, scopes):
    return (
        settings.MCP_ACTIVATION_ENABLED
        and user.is_active
        and user.is_staff
        and "mcp:activate" in scopes
        and user.has_perms(PERMISSIONS)
    )


def definitions(user, scopes, session):
    if not session or not allowed(user, scopes):
        return []
    return [
        {
            "name": "request_practice_activation",
            "description": "Request human confirmation through MCP to activate the exact draft papers and all their questions. The client collects the user decision. Never fabricate confirmation responses or approve on the user behalf.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "paper_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                        "maxItems": 10,
                        "uniqueItems": True,
                    },
                    "request_id": {"type": "string", "format": "uuid"},
                },
                "required": ["paper_ids", "request_id"],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
            },
        }
    ]


def new_session(user, token, params):
    capabilities = params.get("capabilities", {})
    elicitation = (
        capabilities.get("elicitation") if isinstance(capabilities, dict) else None
    )
    if (
        not settings.MCP_ACTIVATION_ENABLED
        or params.get("protocolVersion") != "2025-06-18"
        or not isinstance(elicitation, dict)
    ):
        return None
    if elicitation and "form" not in elicitation:
        return None
    return StaffSession.objects.create(
        actor=user,
        client_id=str(token.application_id),
        expires_at=timezone.now() + timedelta(hours=1),
    )


def find_session(request, user, token):
    value = request.headers.get("Mcp-Session-Id")
    if not value:
        return None
    try:
        ident = uuid.UUID(value)
    except ValueError:
        raise ToolError("Invalid MCP session; reconnect") from None
    session = StaffSession.objects.filter(
        pk=ident,
        actor=user,
        client_id=str(token.application_id),
        expires_at__gt=timezone.now(),
    ).first()
    if not session:
        raise ToolError(
            "MCP session expired or belongs to another connection; reconnect"
        )
    return session


def paper_snapshot(ids, lock=False):
    papers = ExamPaper.objects.filter(pk__in=ids).order_by("pk")
    if lock:
        papers = papers.select_for_update()
    papers = list(papers)
    if len(papers) != len(ids):
        raise ToolError("One or more papers no longer exist")
    if QuestionExtraction.objects.filter(
        exam_paper_id__in=ids, status__in=["pending", "processing"]
    ).exists():
        raise ToolError("Wait until generation has finished")
    courses = Course.objects.order_by("pk")
    if lock:
        courses = courses.select_for_update()
    prefetch_related_objects(papers, Prefetch("course", queryset=courses))
    result = []
    total = 0
    for paper in papers:
        if (
            paper.is_active
            or paper.exam_type not in ("quiz", "practice_exam")
            or not paper.course_id
            or not paper.course.is_active
            or not paper.duration_minutes
            or paper.duration_minutes < 1
        ):
            raise ToolError(
                "Choose inactive course practice papers with an active course and a positive duration"
            )
        questions = paper.questions.order_by("pk")
        if lock:
            questions = questions.select_for_update()
        questions = list(questions)
        sources = QuestionExtraction.objects.defer("chunks", "questions").order_by("pk")
        chapters = Chapter.objects.order_by("pk")
        if lock:
            sources = sources.select_for_update()
            chapters = chapters.select_for_update()
        prefetch_related_objects(
            questions,
            Prefetch("source_extraction", queryset=sources),
            Prefetch("chapter", queryset=chapters),
        )
        total += len(questions)
        if not questions or total > 300:
            raise ToolError("Choose 1–300 questions across the selected papers")
        seen = set()
        fingerprints = []
        warnings = set()
        for q in questions:
            q.exam_paper = paper
            key = q.text.strip().casefold()
            if q.is_active or key in seen:
                raise ToolError(
                    "All selected questions must be inactive and have distinct text within each paper"
                )
            seen.add(key)
            errors, notes = quality_flags(q, set())
            if errors:
                raise ToolError(f"Question {q.pk} needs review: " + "; ".join(errors))
            warnings.update(notes)
            fingerprints.append(
                [
                    q.pk,
                    question_fingerprint(q),
                    digest(q.source_extraction.source_text)
                    if q.source_extraction_id
                    else None,
                ]
            )
        result.append(
            {
                "paper_id": paper.pk,
                "title": paper.title,
                "course_code": paper.course.code,
                "exam_type": paper.exam_type,
                "duration_minutes": paper.duration_minutes,
                "access_level": paper.access_level,
                "year": paper.year,
                "instructions": paper.instructions,
                "question_count": len(questions),
                "question_ids": [q.pk for q in questions],
                "questions_revision": digest(fingerprints),
                "warnings": sorted(warnings),
            }
        )
    return result


@transaction.atomic
def prepare(user, scopes, session, args, rpc_id):
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if (
        not allowed(user, scopes)
        or not session
        or session.actor_id != user.pk
        or session.expires_at <= timezone.now()
    ):
        raise ToolError("Activation permission or valid client session is missing")
    if set(args) != {"paper_ids", "request_id"}:
        raise ToolError(
            "Provide only paper_ids and request_id; approval must come from the user prompt"
        )
    ids = args["paper_ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 10
        or any(type(i) is not int or i < 1 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ToolError("Choose 1–10 distinct positive paper IDs")
    try:
        key = uuid.UUID(str(args["request_id"]))
    except (ValueError, TypeError):
        raise ToolError("request_id must be a UUID") from None
    argument_hash = digest({"paper_ids": sorted(ids)})
    existing = PracticeActivation.objects.filter(
        session=session, request_id=key
    ).first()
    if existing:
        if existing.argument_hash != argument_hash:
            raise ToolError("request_id was already used for different papers")
        if existing.status == "pending":
            raise ToolError(
                "This approval is already awaiting a user response; answer the existing prompt"
            )
        return existing
    # Serialize the global prompt limit. At most two SSE responses may wait for
    # approval, leaving other web threads free to receive their response POSTs.
    Permission.objects.select_for_update().get(
        content_type__app_label="mcp", codename="activate_practice_papers"
    )
    if (
        PracticeActivation.objects.filter(
            status="pending", expires_at__gt=timezone.now()
        ).count()
        >= 2
    ):
        raise ToolError(
            "Two approval prompts are pending; answer them before requesting another"
        )
    snapshot = paper_snapshot(sorted(ids), lock=True)
    return PracticeActivation.objects.create(
        session=session,
        request_id=key,
        rpc_id=rpc_id,
        argument_hash=argument_hash,
        snapshot=snapshot,
        revision=digest(snapshot),
        expires_at=timezone.now() + timedelta(seconds=TTL_SECONDS),
    )


def finish(item, status, result):
    item.status = status
    item.result = result
    item.completed_at = timezone.now()
    item.save(update_fields=["status", "result", "completed_at"])


@transaction.atomic
def answer(user, scopes, session, message):
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if (
        not session
        or not allowed(user, scopes)
        or session.actor_id != user.pk
        or session.expires_at <= timezone.now()
    ):
        raise ToolError("Activation permission or valid client session is missing")
    try:
        ident = uuid.UUID(str(message.get("id")))
    except ValueError:
        raise ToolError("Unknown approval response") from None
    item = (
        PracticeActivation.objects.select_for_update()
        .filter(pk=ident, session=session)
        .first()
    )
    if not item:
        raise ToolError(
            "Approval response belongs to another connection or does not exist"
        )
    if item.status != "pending":
        return
    if item.expires_at <= timezone.now():
        finish(item, "expired", {"status": "expired", "activated": False})
        return
    result = message.get("result", {})
    if not isinstance(result, dict):
        raise ToolError("Malformed approval response")
    if "error" in message or result.get("action") in ("decline", "cancel"):
        finish(item, "declined", {"status": "declined", "activated": False})
        return
    content = result.get("content")
    if (
        result.get("action") != "accept"
        or not isinstance(content, dict)
        or set(content) != {"reviewed", "activate"}
        or any(content[k] is not True for k in content)
    ):
        finish(item, "declined", {"status": "declined", "activated": False})
        return
    try:
        current = paper_snapshot([p["paper_id"] for p in item.snapshot], lock=True)
        if digest(current) != item.revision:
            raise ToolError("Paper content changed; request fresh approval")
    except ToolError as exc:
        finish(
            item, "stale", {"status": "stale", "activated": False, "message": str(exc)}
        )
        return
    ids = [p["paper_id"] for p in current]
    question_ids = [q for p in current for q in p["question_ids"]]
    Question.objects.filter(pk__in=question_ids).update(is_active=True)
    ExamPaper.objects.filter(pk__in=ids).update(
        is_active=True, updated_at=timezone.now()
    )
    result = {
        "status": "activated",
        "activated": True,
        "paper_ids": ids,
        "question_count": len(question_ids),
    }
    Mutation.objects.create(
        actor=user,
        operation="activate_practice_papers",
        request_id=item.pk,
        argument_hash=item.revision,
        before={"papers": item.snapshot},
        after=result,
        result=result,
        channel="mcp",
    )
    finish(item, "activated", result)


@transaction.atomic
def cancel(session, rpc_id):
    # Protocol cancellation refers to the originating tools/call ID, not the
    # server-generated elicitation ID. Completed approvals cannot be undone here.
    for item in PracticeActivation.objects.select_for_update().filter(
        session=session, rpc_id=rpc_id, status="pending"
    ):
        finish(item, "declined", {"status": "declined", "activated": False})


def tool_result(value):
    return {"content": [{"type": "text", "text": json.dumps(value)}], "isError": False}


def stream(item, rpc_id):
    def event(value):
        return "event: message\ndata: " + json.dumps(value) + "\n\n"

    def generate():
        item.refresh_from_db()
        if item.status == "pending" and item.expires_at > timezone.now():
            papers = "\n".join(
                f"{p['paper_id']}: {p['title']} ({p['course_code']}) — {p['question_count']} questions, {p['duration_minutes']} minutes, {p['access_level']}"
                for p in item.snapshot
            )
            notes = sorted({n for p in item.snapshot for n in p["warnings"]})
            message = (
                "Activate these practice papers and all their questions for students?\n"
                + papers
                + "\nTotal: "
                + str(sum(p["question_count"] for p in item.snapshot))
                + " questions.\n"
                + "\n".join(notes)
                + "\nApprove only after checking answers and source material. This approval expires in two minutes."
            )
            yield event(
                {
                    "jsonrpc": "2.0",
                    "id": str(item.pk),
                    "method": "elicitation/create",
                    "params": {
                        "message": message,
                        "requestedSchema": {
                            "type": "object",
                            "properties": {
                                "reviewed": {
                                    "type": "boolean",
                                    "title": "I reviewed the answers and source material",
                                    "default": False,
                                },
                                "activate": {
                                    "type": "boolean",
                                    "title": "Activate these papers and questions for students",
                                    "default": False,
                                },
                            },
                            "required": ["reviewed", "activate"],
                        },
                    },
                }
            )
        while item.status == "pending" and item.expires_at > timezone.now():
            time.sleep(1)
            item.refresh_from_db()
            if item.status == "pending":
                yield ": awaiting user confirmation\n\n"
        if item.status == "pending":
            PracticeActivation.objects.filter(
                pk=item.pk, status="pending", expires_at__lte=timezone.now()
            ).update(
                status="expired",
                completed_at=timezone.now(),
                result={"status": "expired", "activated": False},
            )
            item.refresh_from_db()
        yield event(
            {"jsonrpc": "2.0", "id": rpc_id, "result": tool_result(item.result)}
        )

    response = StreamingHttpResponse(generate(), content_type="text/event-stream")
    response["Cache-Control"] = "no-store"
    response["X-Accel-Buffering"] = "no"
    return response
