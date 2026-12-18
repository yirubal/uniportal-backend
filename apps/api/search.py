"""Live, database-side catalog search. No answer fields enter search documents.

Documents are assembled from current rows so bulk moderation/imports take effect
immediately too. Only paged result objects are hydrated, never the question bank.
"""
import json
import re
import unicodedata
from pathlib import PurePosixPath

from django.db import connection
from django.db.models import (
    Aggregate, Case, Count, Exists, F, Func, IntegerField, OuterRef, Prefetch,
    Q, Subquery, TextField, Value, When,
)
from django.db.models.functions import Coalesce, Concat

from apps.content.models import Course, CoursePlacement, Resource
from apps.quiz.models import ExamPaper, Question


def normalize(value):
    value = unicodedata.normalize('NFKC', value or '').lower()
    return re.sub(r'[^\w]+|_', ' ', value, flags=re.UNICODE).strip()


class Normalize(Func):
    function = 'uniportal_search_normalize'
    output_field = TextField()

    def as_postgresql(self, compiler, connection, **extra_context):
        return super().as_sql(
            compiler, connection,
            template=("trim(regexp_replace(regexp_replace(lower(normalize(%(expressions)s, NFKC)), "
                      "'[^[:alnum:] ]+', ' ', 'g'), ' {2,}', ' ', 'g'))"),
            **extra_context,
        )


class JoinText(Aggregate):
    function = 'STRING_AGG'
    template = "%(function)s(%(expressions)s, ' ')"
    output_field = TextField()

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, function='GROUP_CONCAT', **extra_context)


class TagsText(Func):
    function = 'uniportal_search_tags'
    output_field = TextField()

    def as_postgresql(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, template=(
            "(SELECT string_agg(value, ' ') FROM jsonb_array_elements_text("
            "CASE WHEN jsonb_typeof(%(expressions)s) = 'array' THEN %(expressions)s ELSE '[]'::jsonb END))"
        ), **extra_context)


def joined(queryset, group, expression):
    return Coalesce(Subquery(
        queryset.order_by().values(group).annotate(text=JoinText(expression)).values('text')[:1],
        output_field=TextField(),
    ), Value(''), output_field=TextField())


def text(*expressions):
    parts = []
    for expression in expressions:
        if parts:
            parts.append(Value(' '))
        parts.append(expression)
    return Concat(*parts, output_field=TextField()) if len(parts) > 1 else parts[0]


def visible_courses():
    return Course.objects.filter(is_active=True)


def visible_resources():
    return Resource.objects.filter(
        status=Resource.STATUS_PUBLISHED,
        courses__in=visible_courses(),
    ).exclude(file='').distinct()


def visible_papers():
    return ExamPaper.objects.filter(is_active=True).filter(
        Q(course__is_active=True) | Q(course__isnull=True, department__is_active=True),
    ).filter(Exists(Question.objects.filter(exam_paper_id=OuterRef('pk'), is_active=True)))


def course_departments():
    return CoursePlacement.objects.filter(
        course_id=OuterRef('pk'), department__is_active=True,
    )


def catalog_documents(category):
    if connection.vendor == 'sqlite':
        connection.ensure_connection()
        connection.connection.create_function('uniportal_search_normalize', 1, normalize, deterministic=True)
        def tags_text(value):
            tags = json.loads(value or '[]')
            return ' '.join(str(tag) for tag in tags) if isinstance(tags, list) else ''
        connection.connection.create_function('uniportal_search_tags', 1, tags_text, deterministic=True)
    if category == 'courses':
        rows = visible_courses()
        title = F('name')
        metadata = joined(course_departments(), 'course_id', F('department__name'))
        codes = F('code')
        body = Value('')
    elif category == 'resources':
        rows = visible_resources()
        linked = Course.objects.filter(resources=OuterRef('pk'), is_active=True)
        title = F('title')
        # Resource has no description/tags columns; original_caption is its
        # descriptive metadata. File names and extracted bodies are excluded.
        metadata = text(F('original_caption'), joined(linked, 'resources', text(F('name'), F('code'))))
        codes = joined(linked, 'resources', F('code'))
        body = Value('')
    else:
        rows = visible_papers()
        questions = Question.objects.filter(exam_paper_id=OuterRef('pk'), is_active=True)
        title = F('title')
        metadata = text(
            Coalesce(F('course__name'), Value('')), Coalesce(F('course__code'), Value('')),
            joined(questions, 'exam_paper_id', text(
                TagsText('topic_tags'),
                Case(When(chapter__is_active=True, then=F('chapter__title')), default=Value('')),
            )),
        )
        codes = Coalesce(F('course__code'), Value(''))
        body = joined(questions, 'exam_paper_id', F('text'))
    return rows.annotate(
        search_title=Normalize(title), search_metadata=Normalize(metadata),
        search_body=Normalize(body), search_codes=Normalize(codes),
    )


def typo_pattern(term):
    """One insertion/deletion/substitution/transposition, alphabetic words only."""
    variants = {re.escape(term)}
    for i in range(len(term)):
        left, right = re.escape(term[:i]), re.escape(term[i + 1:])
        variants.update((left + right, left + '[[:alpha:]]' + right))
        if i + 1 < len(term):
            variants.add(re.escape(term[:i] + term[i + 1] + term[i] + term[i + 2:]))
    for i in range(len(term) + 1):
        variants.add(re.escape(term[:i]) + '[[:alpha:]]' + re.escape(term[i:]))
    return '(^| )(' + '|'.join(sorted(variants)) + ')( |$)'


def regex(pattern):
    # SQLite's REGEXP uses Python re, PostgreSQL uses POSIX classes.
    return pattern.replace('[[:alpha:]]', '[^\\W\\d_]') if connection.vendor == 'sqlite' else pattern


def search_page(rows, query, department_id, category, offset, limit):
    """Materialize each live document once, not once per ranking expression.

    The CTE is request-local: no stale persisted copies or update hooks. Values
    are always bound parameters; column identifiers below are a fixed whitelist.
    """
    if category == 'courses':
        own = Exists(course_departments().filter(department_id=department_id))
    elif category == 'resources':
        own = Exists(CoursePlacement.objects.filter(
            course__resources=OuterRef('pk'), department_id=department_id,
        ))
    else:
        own = Q(department_id=department_id) | Q(course_id__in=CoursePlacement.objects.filter(
            department_id=department_id,
        ).values('course_id')) if department_id else Q(pk__in=[])
    documents = rows.annotate(search_own=Case(
        When(own, then=Value(1)), default=Value(0), output_field=IntegerField(),
    )).order_by().values('pk', 'search_title', 'search_metadata', 'search_body', 'search_codes', 'search_own')
    document_sql, document_params = documents.query.sql_with_params()
    query = re.sub(r'(?<=[^\W\d_]) +(?=\d)', '', normalize(query))
    terms = list(dict.fromkeys(query.split()))
    fields = ('search_title', 'search_metadata', 'search_body', 'search_codes')
    operator = '~' if connection.vendor == 'postgresql' else 'REGEXP'

    def matches(columns, pattern):
        return '(' + ' OR '.join(f'{column} {operator} %s' for column in columns) + ')', [regex(pattern)] * len(columns)

    filters, filter_params, scores, score_params = [], [], [], []
    for term in terms:
        code = bool(re.search(r'\d', term))
        literal = re.escape(term)
        if code:
            literal = re.sub(r'(?<=[^\W\d_])(?=\d)', ' *', literal)
        exact = '(^| )' + literal + '( |$)'
        prefix = '(^| )' + literal + ('[a-z]*' if code else '[^ ]*') + '( |$)'
        predicates, values = matches(fields, prefix)
        if term.isalpha() and len(term) >= 5:
            fuzzy, fuzzy_params = matches(fields, typo_pattern(term))
            predicates = '(' + predicates + ' OR ' + fuzzy + ')'
            values += fuzzy_params
        filters.append(predicates)
        filter_params += values
        cases = []
        for columns, pattern, weight in (
            (('search_title',), exact, 40), (('search_title',), prefix, 30),
            (('search_metadata', 'search_codes'), exact, 20), (fields, exact, 10), (fields, prefix, 5),
        ):
            condition, parameters = matches(columns, pattern)
            cases.append(f'WHEN {condition} THEN {weight}')
            score_params += parameters
        scores.append('CASE ' + ' '.join(cases) + ' ELSE 1 END')
    if terms:
        code_literal = ' *'.join(map(re.escape, re.findall(r'[^\W\d_]+|\d+', query)))
        scores.append(f'CASE WHEN search_title = %s OR search_codes {operator} %s THEN 10000 '
                      'WHEN search_title LIKE %s THEN 1000 ELSE 0 END')
        score_params += [query, '(^| )' + code_literal + '( |$)', query + '%']
    where = ' AND '.join(filters) or 'TRUE'
    cte = 'WITH documents AS MATERIALIZED (' + document_sql + ') '
    score = ' + '.join(scores) or 'CASE WHEN TRUE THEN 0 ELSE 0 END'
    with connection.cursor() as cursor:
        if limit:
            sql = (cte + ', matched AS MATERIALIZED (SELECT pk, search_own, (' + score +
                   ') AS score FROM documents WHERE ' + where + ') '
                   'SELECT totals.total, page.pk FROM (SELECT COUNT(*) AS total FROM matched) totals '
                   'LEFT JOIN (SELECT pk, score, search_own FROM matched '
                   'ORDER BY score DESC, search_own DESC, pk ASC LIMIT %s OFFSET %s) page ON TRUE '
                   'ORDER BY page.score DESC, page.search_own DESC, page.pk ASC')
            cursor.execute(sql, [*document_params, *score_params, *filter_params, limit, offset])
            found = cursor.fetchall()
            count = found[0][0]
            ids = [row[1] for row in found if row[1] is not None]
        else:
            cursor.execute(cte + 'SELECT COUNT(*) FROM documents WHERE ' + where,
                           [*document_params, *filter_params])
            count = cursor.fetchone()[0]
            ids = []
    # Recheck visibility at hydration as moderation can happen between queries.
    visible = {'courses': visible_courses, 'resources': visible_resources, 'practice': visible_papers}[category]
    ordered = visible().filter(pk__in=ids).order_by(Case(
        *(When(pk=pk, then=Value(index)) for index, pk in enumerate(ids)),
        default=Value(0), output_field=IntegerField(),
    ))
    return count, ordered


def scope_rows(rows, category, department_id=None, course_id=None):
    if department_id:
        courses = CoursePlacement.objects.filter(
            department_id=department_id, department__is_active=True,
        ).values('course_id')
        if category == 'courses':
            rows = rows.filter(pk__in=courses)
        elif category == 'resources':
            rows = rows.filter(courses__in=courses).distinct()
        else:
            rows = rows.filter(Q(course_id__in=courses) | Q(department_id=department_id))
    if course_id:
        rows = rows.filter(**{'courses': course_id} if category == 'resources' else
                           {'pk' if category == 'courses' else 'course_id': course_id})
    return rows


def course_results(rows):
    rows = list(rows.prefetch_related(Prefetch(
        'placements', queryset=CoursePlacement.objects.filter(department__is_active=True).select_related('department'),
    )))
    ids = [row.pk for row in rows]
    resources = dict(visible_resources().filter(courses__in=ids).values('courses').annotate(
        total=Count('pk', distinct=True)).values_list('courses', 'total'))
    papers = dict(visible_papers().filter(course_id__in=ids).values('course_id').annotate(
        total=Count('pk', distinct=True)).values_list('course_id', 'total'))
    return [{
        'id': row.pk, 'name': row.name, 'code': row.code,
        'department_name': ', '.join(sorted({p.department.name for p in row.placements.all()})),
        'resources_count': resources.get(row.pk, 0), 'practice_count': papers.get(row.pk, 0),
    } for row in rows]


def results(rows, category, student):
    if category == 'courses':
        return course_results(rows)
    if category == 'resources':
        return [{
            'id': row.pk, 'title': row.title,
            'course_names': [c.name for c in row.courses.all()],
            'file_extension': PurePosixPath(row.file.name).suffix.lstrip('.').lower() or None,
            # Same adoption-period policy as ResourceSerializer/download API.
            'is_locked': False,
        } for row in rows.prefetch_related(Prefetch('courses', queryset=visible_courses().order_by('name', 'pk')))]
    return [{
        'id': row.pk, 'title': row.title,
        'course': {'id': row.course_id, 'name': row.course.name, 'code': row.course.code} if row.course_id else None,
        'exam_type': row.exam_type, 'total_questions': row.active_question_count,
        'is_locked': row.access_level == ExamPaper.ACCESS_PREMIUM and not student.is_premium,
    } for row in rows.select_related('course').annotate(
        active_question_count=Count('questions', filter=Q(questions__is_active=True), distinct=True),
    )]
