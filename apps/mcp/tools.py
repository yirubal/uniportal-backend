"""Read-only MCP tools over the academic catalogue.

Every handler here is a read. Nothing writes to the database, runs OCR or Gemini,
or streams file bytes through Django. Errors the caller can fix raise ToolError,
which the view returns as `isError: true`.
"""
from django.conf import settings
from django.db.models import Count, Prefetch, Q, prefetch_related_objects
from django.db.models.functions import Length
from storages.backends.s3 import S3Storage

from apps.content.delivery import resource_file_url, resource_filename
from apps.content.models import Course, CoursePlacement, Department, FileInbox, Resource
from apps.quiz.models import Chapter, ExamPaper, Question

DEFAULT_PER_PAGE = 20
MAX_PER_PAGE = 50
TEXT_LIMIT_MAX = 20000
SNIPPET_LENGTH = 300
SNIPPET_LEAD = 100

RESOURCE_STATUSES = [value for value, _ in Resource.STATUS_CHOICES]
RESOURCE_TYPES = [value for value, _ in Resource.TYPE_CHOICES]
INBOX_STATUSES = [value for value, _ in FileInbox.STATUS_CHOICES]


class ToolError(Exception):
    """A problem the caller can fix: bad input or a missing record."""


class UnknownTool(Exception):
    pass


# ── Argument helpers ─────────────────────────────────────────────────────────

def _check_args(args, allowed):
    unknown = set(args) - set(allowed)
    if unknown:
        raise ToolError(f'Unknown argument(s): {", ".join(sorted(unknown))}')


def _int(args, name, *, default=None, minimum=None, maximum=None, required=False):
    value = args.get(name)
    if value is None:
        if required:
            raise ToolError(f'{name} is required')
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f'{name} must be an integer')
    if minimum is not None and value < minimum:
        raise ToolError(f'{name} must be at least {minimum}')
    if maximum is not None and value > maximum:
        raise ToolError(f'{name} must be at most {maximum}')
    return value


def _str(args, name, *, required=False, max_length=200):
    value = args.get(name)
    if value is None:
        if required:
            raise ToolError(f'{name} is required')
        return None
    if not isinstance(value, str):
        raise ToolError(f'{name} must be a string')
    value = value.strip()
    if not value:
        if required:
            raise ToolError(f'{name} is required')
        return None
    if len(value) > max_length:
        raise ToolError(f'{name} must be at most {max_length} characters')
    return value


def _choice(args, name, choices, default=None):
    value = _str(args, name, max_length=50)
    if value is None:
        return default
    if value not in choices:
        raise ToolError(f'{name} must be one of: {", ".join(choices)}')
    return value


def _bool(args, name, default):
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise ToolError(f'{name} must be true or false')
    return value


def _paginate(queryset, args, serialize):
    page = _int(args, 'page', default=1, minimum=1)
    per_page = _int(args, 'per_page', default=DEFAULT_PER_PAGE, minimum=1, maximum=MAX_PER_PAGE)
    total = queryset.count()
    start = (page - 1) * per_page
    items = [serialize(obj) for obj in queryset[start:start + per_page]]
    return {
        'items': items,
        'page': page,
        'per_page': per_page,
        'total': total,
        'has_next': start + per_page < total,
    }


def _get_course(code):
    course = Course.objects.filter(code__iexact=code).first()
    if course is None:
        raise ToolError(f'Course {code} not found')
    return course


def _get_resource(resource_id, queryset=None):
    resource = (queryset if queryset is not None else Resource.objects.all()).filter(pk=resource_id).first()
    if resource is None:
        raise ToolError(f'Resource {resource_id} not found')
    return resource


def _placement(placement):
    return {
        'department': placement.department.name,
        'department_id': placement.department_id,
        'program': placement.program,
        'year': placement.year,
        'period': placement.period,
    }


def _placements_prefetch():
    return Prefetch(
        'placements',
        queryset=CoursePlacement.objects.select_related('department').order_by('year', 'period', 'department__name'),
    )


# ── Tools ────────────────────────────────────────────────────────────────────

def list_departments(args):
    _check_args(args, {'page', 'per_page'})
    queryset = Department.objects.filter(is_active=True).order_by('level', 'name')
    return _paginate(queryset, args, lambda d: {'id': d.id, 'name': d.name, 'level': d.level})


def list_courses(args):
    _check_args(args, {'department_id', 'year', 'period', 'query', 'page', 'per_page'})
    # One filter() call keeps the department/year/period conditions on the same placement row.
    placement_filters = {}
    department_id = _int(args, 'department_id', minimum=1)
    if department_id is not None:
        placement_filters['placements__department_id'] = department_id
    year = _int(args, 'year', minimum=1, maximum=5)
    if year is not None:
        placement_filters['placements__year'] = year
    period = _int(args, 'period', minimum=1, maximum=3)
    if period is not None:
        placement_filters['placements__period'] = period

    queryset = Course.objects.filter(is_active=True)
    if placement_filters:
        queryset = queryset.filter(**placement_filters)
    query = _str(args, 'query')
    if query:
        queryset = queryset.filter(Q(code__icontains=query) | Q(name__icontains=query))
    queryset = queryset.distinct().order_by('name').prefetch_related(_placements_prefetch())

    return _paginate(queryset, args, lambda c: {
        'code': c.code,
        'name': c.name,
        'placements': [_placement(p) for p in c.placements.all()],
    })


def get_course(args):
    _check_args(args, {'code'})
    course = _get_course(_str(args, 'code', required=True, max_length=20))
    prefetch_related_objects([course], _placements_prefetch())
    counts = {
        'resources_published': course.resources.filter(status=Resource.STATUS_PUBLISHED).count(),
        'chapters': course.chapters.filter(is_active=True).count(),
        'exam_papers': course.exam_papers.filter(is_active=True).count(),
        'questions': Question.objects.filter(is_active=True).filter(
            Q(exam_paper__course=course) | Q(chapter__course=course)
        ).distinct().count(),
    }
    return {
        'code': course.code,
        'name': course.name,
        'description': course.description,
        'is_active': course.is_active,
        'placements': [_placement(p) for p in course.placements.all()],
        'counts': counts,
    }


def list_resources(args):
    _check_args(args, {'course_code', 'status', 'file_type', 'page', 'per_page'})
    course = _get_course(_str(args, 'course_code', required=True, max_length=20))
    status = _choice(args, 'status', RESOURCE_STATUSES, default=Resource.STATUS_PUBLISHED)
    file_type = _choice(args, 'file_type', RESOURCE_TYPES)

    queryset = course.resources.filter(status=status)
    if file_type:
        queryset = queryset.filter(file_type=file_type)
    # Length() reads the stored text size without transferring the text itself.
    queryset = queryset.defer('extracted_text').annotate(
        text_length=Length('extracted_text'),
    ).order_by('-created_at', '-pk')

    return _paginate(queryset, args, lambda r: {
        'id': r.id,
        'title': r.title,
        'file_type': r.file_type,
        'source': r.source,
        'access_level': r.access_level,
        'status': r.status,
        'created_at': r.created_at,
        'has_text': r.text_length > 0,
        'text_length': r.text_length,
    })


def get_resource_text(args):
    _check_args(args, {'resource_id', 'offset', 'limit'})
    resource = _get_resource(_int(args, 'resource_id', required=True, minimum=1))
    offset = _int(args, 'offset', default=0, minimum=0)
    limit = _int(args, 'limit', default=TEXT_LIMIT_MAX, minimum=1, maximum=TEXT_LIMIT_MAX)
    text = resource.extracted_text or ''
    total = len(text)
    chunk = text[offset:offset + limit]
    end = offset + len(chunk)
    return {
        'resource_id': resource.id,
        'title': resource.title,
        'offset': offset,
        'limit': limit,
        'text': chunk,
        'total_length': total,
        'next_offset': end if end < total else None,
    }


def _uses_r2(resource):
    return isinstance(resource.file.storage, S3Storage)


def get_download_url(args):
    _check_args(args, {'resource_id'})
    resource = _get_resource(
        _int(args, 'resource_id', required=True, minimum=1),
        queryset=Resource.objects.defer('extracted_text'),
    )
    if not resource.file:
        raise ToolError(f'Resource {resource.id} has no stored file')
    if not _uses_r2(resource):
        # The shared helper only signs R2 links here; local storage needs a student request.
        raise ToolError('Download links are only available when files are stored on Cloudflare R2')
    return {
        'resource_id': resource.id,
        'file_name': resource_filename(resource),
        'url': resource_file_url(resource, None),
        'expires_in_seconds': settings.RESOURCE_LINK_TTL_SECONDS,
    }


def _window(text, index):
    if len(text) <= SNIPPET_LENGTH:
        return text
    start = max(0, min(index - SNIPPET_LEAD, len(text) - SNIPPET_LENGTH)) if index >= 0 else 0
    return text[start:start + SNIPPET_LENGTH]


def _search_snippet(resource, query):
    needle = query.lower()
    text = ' '.join((resource.extracted_text or '').split())
    caption = ' '.join((resource.original_caption or '').split())
    title = ' '.join(resource.title.split())
    for source in (text, caption, title):
        index = source.lower().find(needle)
        if index >= 0:
            return _window(source, index)
    return _window(text or caption or title, -1)


def search_resources(args):
    _check_args(args, {'query', 'course_code', 'status', 'page', 'per_page'})
    query = _str(args, 'query', required=True, max_length=200)
    status = _choice(args, 'status', RESOURCE_STATUSES, default=Resource.STATUS_PUBLISHED)

    queryset = Resource.objects.filter(status=status)
    course_code = _str(args, 'course_code', max_length=20)
    if course_code:
        queryset = queryset.filter(courses=_get_course(course_code))
    queryset = queryset.filter(
        Q(title__icontains=query)
        | Q(original_caption__icontains=query)
        | Q(extracted_text__icontains=query)
    ).distinct().order_by('-created_at', '-pk').prefetch_related(
        Prefetch('courses', queryset=Course.objects.only('id', 'code'))
    )

    return _paginate(queryset, args, lambda r: {
        'id': r.id,
        'title': r.title,
        'course_codes': sorted(c.code for c in r.courses.all()),
        'snippet': _search_snippet(r, query),
    })


def list_exam_papers(args):
    _check_args(args, {'course_code', 'page', 'per_page'})
    course = _get_course(_str(args, 'course_code', required=True, max_length=20))
    queryset = ExamPaper.objects.filter(course=course).annotate(
        active_question_count=Count('questions', filter=Q(questions__is_active=True)),
    ).order_by('-year', '-pk')
    return _paginate(queryset, args, lambda p: {
        'id': p.id,
        'title': p.title,
        'exam_type': p.exam_type,
        'year': p.year,
        'duration_minutes': p.duration_minutes,
        'question_count': p.active_question_count,
        'is_active': p.is_active,
    })


def _question(question, include_answers):
    data = {
        'id': question.id,
        'text': question.text,
        'question_type': question.question_type,
        'options': question.available_options,
        'chapter': {'number': question.chapter.number, 'title': question.chapter.title}
        if question.chapter else None,
        'difficulty': question.difficulty,
        'topic_tags': question.topic_tags,
        'is_active': question.is_active,
    }
    if include_answers:
        data['correct_option'] = question.correct_option
        data['explanation'] = question.explanation
    return data


def get_exam_paper(args):
    _check_args(args, {'paper_id', 'include_answers', 'page', 'per_page'})
    paper_id = _int(args, 'paper_id', required=True, minimum=1)
    include_answers = _bool(args, 'include_answers', True)
    paper = ExamPaper.objects.select_related('course', 'department').filter(pk=paper_id).first()
    if paper is None:
        raise ToolError(f'Exam paper {paper_id} not found')
    # Inactive questions stay visible here so staff can review drafts before activation.
    queryset = Question.objects.filter(exam_paper=paper).select_related('chapter').order_by('id')
    return {
        'paper': {
            'id': paper.id,
            'title': paper.title,
            'exam_type': paper.exam_type,
            'year': paper.year,
            'duration_minutes': paper.duration_minutes,
            'is_active': paper.is_active,
            'course_code': paper.course.code if paper.course else None,
            'department': paper.department.name if paper.department else None,
        },
        'questions': _paginate(queryset, args, lambda q: _question(q, include_answers)),
    }


def list_chapters(args):
    _check_args(args, {'course_code', 'page', 'per_page'})
    course = _get_course(_str(args, 'course_code', required=True, max_length=20))
    queryset = Chapter.objects.filter(course=course).annotate(
        active_question_count=Count('questions', filter=Q(questions__is_active=True)),
    ).order_by('order', 'number')
    return _paginate(queryset, args, lambda c: {
        'id': c.id,
        'number': c.number,
        'title': c.title,
        'is_active': c.is_active,
        'question_count': c.active_question_count,
    })


def list_inbox(args):
    _check_args(args, {'status', 'page', 'per_page'})
    status = _choice(args, 'status', INBOX_STATUSES)
    queryset = FileInbox.objects.defer('extracted_text').annotate(
        text_length=Length('extracted_text'),
    )
    if status:
        queryset = queryset.filter(processing_status=status)
    queryset = queryset.order_by('-posted_date', '-pk')
    return _paginate(queryset, args, lambda f: {
        'id': f.id,
        'file_name': f.original_filename,
        'status': f.processing_status,
        'created_at': f.created_at,
        'has_text': f.text_length > 0,
        'assigned_resource_id': f.assigned_resource_id,
    })


# ── Registry ─────────────────────────────────────────────────────────────────

_PAGE_PROPERTIES = {
    'page': {'type': 'integer', 'minimum': 1, 'default': 1, 'description': 'Page number, starting at 1.'},
    'per_page': {'type': 'integer', 'minimum': 1, 'maximum': MAX_PER_PAGE,
                 'default': DEFAULT_PER_PAGE, 'description': f'Items per page (max {MAX_PER_PAGE}).'},
}
_COURSE_CODE = {'type': 'string', 'maxLength': 20, 'description': 'Course code, e.g. "CS101".'}
_RESOURCE_ID = {'type': 'integer', 'minimum': 1, 'description': 'Resource id.'}
_STATUS_RESOURCE = {'type': 'string', 'enum': RESOURCE_STATUSES, 'default': 'published',
                    'description': 'Resource status filter.'}


def _tool(name, description, properties, handler, *, required=(), paged=False):
    properties = dict(properties)
    if paged:
        properties.update(_PAGE_PROPERTIES)
    return {
        'name': name,
        'description': description,
        'inputSchema': {
            'type': 'object',
            'properties': properties,
            'required': list(required),
            'additionalProperties': False,
        },
        'annotations': {'readOnlyHint': True},
        'handler': handler,
    }


_TOOLS = [
    _tool('list_departments', 'List active departments with id, name and level.',
          {}, list_departments, paged=True),
    _tool('list_courses',
          'List active courses with their placements (department, program, year, period). '
          'Optional filters narrow the courses; department, year and period match the same placement.',
          {
              'department_id': {'type': 'integer', 'minimum': 1},
              'year': {'type': 'integer', 'minimum': 1, 'maximum': 5},
              'period': {'type': 'integer', 'minimum': 1, 'maximum': 3},
              'query': {'type': 'string', 'maxLength': 200, 'description': 'Matches code or name.'},
          }, list_courses, paged=True),
    _tool('get_course', 'Get one course: details, placements, and counts of published resources, '
          'active chapters, active exam papers and active questions.',
          {'code': _COURSE_CODE}, get_course, required=['code']),
    _tool('list_resources',
          'List resources for a course. Defaults to published. Returns text presence and size, not the text.',
          {'course_code': _COURSE_CODE, 'status': _STATUS_RESOURCE,
           'file_type': {'type': 'string', 'enum': RESOURCE_TYPES}},
          list_resources, required=['course_code'], paged=True),
    _tool('get_resource_text',
          'Read a slice of the stored extracted text of a resource. Only reads what is stored; '
          'never runs OCR. Use next_offset to continue.',
          {'resource_id': _RESOURCE_ID,
           'offset': {'type': 'integer', 'minimum': 0, 'default': 0},
           'limit': {'type': 'integer', 'minimum': 1, 'maximum': TEXT_LIMIT_MAX, 'default': TEXT_LIMIT_MAX}},
          get_resource_text, required=['resource_id']),
    _tool('get_download_url',
          f'Get a short-lived signed download link for a resource (valid about '
          f'{settings.RESOURCE_LINK_TTL_SECONDS // 60} minutes). Works only with Cloudflare R2 storage.',
          {'resource_id': _RESOURCE_ID}, get_download_url, required=['resource_id']),
    _tool('search_resources',
          'Search resources by title, original caption and extracted text (case-insensitive). '
          'Returns a snippet around the first match.',
          {'query': {'type': 'string', 'minLength': 1, 'maxLength': 200},
           'course_code': _COURSE_CODE, 'status': _STATUS_RESOURCE},
          search_resources, required=['query'], paged=True),
    _tool('list_exam_papers', 'List exam papers for a course with active question counts.',
          {'course_code': _COURSE_CODE}, list_exam_papers, required=['course_code'], paged=True),
    _tool('get_exam_paper',
          'Get an exam paper with its questions: options, chapter, difficulty, and (unless '
          'include_answers is false) correct option and explanation. Inactive questions are included and flagged.',
          {'paper_id': {'type': 'integer', 'minimum': 1},
           'include_answers': {'type': 'boolean', 'default': True}},
          get_exam_paper, required=['paper_id'], paged=True),
    _tool('list_chapters', 'List chapters for a course with active question counts.',
          {'course_code': _COURSE_CODE}, list_chapters, required=['course_code'], paged=True),
    _tool('list_inbox', 'Read-only view of the file inbox: file name, status, text presence and assigned resource.',
          {'status': {'type': 'string', 'enum': INBOX_STATUSES}}, list_inbox, paged=True),
]

_BY_NAME = {tool['name']: tool for tool in _TOOLS}


def tool_definitions():
    """The `tools/list` payload: no handlers, JSON-serialisable."""
    return [{k: v for k, v in tool.items() if k != 'handler'} for tool in _TOOLS]


def has_tool(name):
    return name in _BY_NAME


def call_tool(name, arguments):
    if name not in _BY_NAME:
        raise UnknownTool(name)
    return _BY_NAME[name]['handler'](arguments)
