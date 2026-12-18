from datetime import timedelta
from unittest.mock import patch

from django.core.cache import caches
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import Student
from apps.content.models import Course, CoursePlacement, Department, Resource
from apps.quiz.models import Chapter, ExamPaper, Question
from .throttles import SearchRateThrottle
from .views import _generate_jwt


class UnifiedSearchTests(APITestCase):
    def setUp(self):
        caches['throttles'].clear()
        self.department = Department.objects.create(name='Computing')
        self.other = Department.objects.create(name='Engineering')
        self.student = Student.objects.create(telegram_id=984001, first_name='Search', preferred_department=self.department)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + _generate_jwt(self.student))
        self.course = self.add_course('Algorithms', 'CS301', self.department)
        self.shared = self.add_course('Applied mathematics', 'MA101', self.other)
        CoursePlacement.objects.create(course=self.course, department=self.other, program='distance', year=1, period=1)
        self.resource = Resource.objects.create(title='Recursion worksheet', file='resources/worksheet.PDF', status='published', access_level='premium')
        self.resource.courses.add(self.course, self.shared)
        self.paper = self.add_paper(self.course, 'Revision quiz')
        self.chapter = Chapter.objects.create(course=self.course, number=1, title='Trees')
        self.question = Question.objects.create(exam_paper=self.paper, chapter=self.chapter,
            text='Explain recursion with a stack', topic_tags=['Functions'],
            option_a='privateoption', correct_option='a', explanation='privateexplanation')

    def add_course(self, name, code, department=None):
        course = Course.objects.create(name=name, code=code)
        CoursePlacement.objects.create(course=course, department=department or self.department,
            program='regular', year=1, period=1)
        return course

    def add_paper(self, course, title, year=2026, **kwargs):
        return ExamPaper.objects.create(course=course, title=title, exam_type='quiz', year=year,
                                       access_level='premium', duration_minutes=30, **kwargs)

    def search(self, q='CS301', **kwargs):
        response = self.client.get('/api/search/', {'q': q, **kwargs})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_exact_codes_spacing_unicode_and_shared_entities(self):
        for query in ('CS301', 'cs 301', 'ＣＳ３０１', 'CS-301'):
            data = self.search(query)
            self.assertEqual(data['counts'], {'courses': 1, 'resources': 1, 'practice': 1})
            self.assertEqual(data['courses'][0]['id'], self.course.pk)
            self.assertEqual(data['resources'][0]['course_names'], ['Algorithms', 'Applied mathematics'])
            self.assertEqual(data['courses'][0]['department_name'], 'Computing, Engineering')
        self.assertEqual(self.search('CS305')['counts'], dict(courses=0, resources=0, practice=0))

    def test_question_topic_chapter_multiword_and_no_answer_search(self):
        for query in ('stack', 'Functions', 'Trees', 'revision stack', 'recursion stack'):
            self.assertEqual(self.search(query)['counts']['practice'], 1)
        for query in ('privateoption', 'privateexplanation', 'stack bananas'):
            self.assertEqual(self.search(query)['counts']['practice'], 0)
        data = self.search('stack')['practice'][0]
        self.assertEqual(set(data), {'id', 'title', 'course', 'exam_type', 'total_questions', 'is_locked'})

    def test_prefix_and_limited_typo_tolerance(self):
        for query in ('recur', 'recusrion', 'recusion', 'recursioon', 'recursxon'):
            self.assertEqual(self.search(query)['counts']['resources'], 1)
        self.assertEqual(self.search('reczzzon')['counts']['resources'], 0)

    def test_non_latin_and_punctuation(self):
        self.course.name = 'ሒሳብ ትምህርት — Café'
        self.course.save()
        self.assertEqual(self.search('ሒሳብ')['courses'][0]['id'], self.course.pk)
        self.assertEqual(self.search('cafe\u0301')['courses'][0]['id'], self.course.pk)
        self.assertEqual(self.search("' OR 1=1 --")['counts']['courses'], 0)
        self.question.topic_tags = ['ትምህርት']
        self.question.save()
        self.assertEqual(self.search('ትምህርት')['counts']['practice'], 1)

    def test_department_scope_and_course_browse(self):
        data = self.search('', course_id=self.course.pk)
        self.assertEqual(data['counts'], dict(courses=1, resources=1, practice=1))
        data = self.search('no matches', course_id=self.course.pk)
        self.assertEqual(data['counts'], dict(courses=0, resources=0, practice=0))
        self.assertEqual(data['course']['resources_count'], 1)
        self.assertEqual(self.search('mathematics', scope='department')['counts']['courses'], 0)
        self.assertEqual(self.search('mathematics')['counts']['courses'], 1)
        self.assertEqual(self.client.get('/api/search/', {'course_id': self.shared.pk, 'scope': 'department'}).status_code, 404)
        self.student.preferred_department = None
        self.student.save()
        self.assertEqual(self.client.get('/api/search/', {'q': 'stack', 'scope': 'department'}).status_code, 400)

    def test_publication_changes_and_bulk_edits_are_immediate(self):
        Question.objects.filter(pk=self.question.pk).update(is_active=False)
        self.assertEqual(self.search('CS301')['counts']['practice'], 0)
        Question.objects.filter(pk=self.question.pk).update(is_active=True, text='Newuniquephrase')
        self.assertEqual(self.search('stack')['counts']['practice'], 0)
        self.assertEqual(self.search('Newuniquephrase')['counts']['practice'], 1)
        ExamPaper.objects.filter(pk=self.paper.pk).update(is_active=False)
        self.assertEqual(self.search('Newuniquephrase')['counts']['practice'], 0)
        Resource.objects.filter(pk=self.resource.pk).update(status='pending')
        self.assertEqual(self.search('recursion')['counts']['resources'], 0)
        Resource.objects.filter(pk=self.resource.pk).update(status='published', file='')
        self.assertEqual(self.search('recursion')['counts']['resources'], 0)

    def test_inactive_courses_are_hidden(self):
        self.course.is_active = False
        self.course.save()
        self.assertEqual(self.search('CS301')['counts'], dict(courses=0, resources=0, practice=0))
        self.assertEqual(self.client.get('/api/search/', {'course_id': self.course.pk}).status_code, 404)

    def test_subscription_flags_and_no_download_urls(self):
        for days, expected in ((-1, True), (1, False)):
            self.student.subscription_status = 'premium'
            self.student.subscription_expiry = timezone.now() + timedelta(days=days)
            self.student.save()
            data = self.search()
            self.assertEqual(data['practice'][0]['is_locked'], expected)
            self.assertFalse(data['resources'][0]['is_locked'])
            self.assertEqual(data['resources'][0]['file_extension'], 'pdf')
            self.assertEqual(set(data['resources'][0]), {'id', 'title', 'course_names', 'file_extension', 'is_locked'})
            direct = self.client.get(f'/api/exams/{self.paper.pk}/questions/', {'mode': 'simulation'})
            self.assertEqual(direct.status_code, 403 if expected else 200)

    def test_exit_papers_have_no_invented_course(self):
        paper = ExamPaper.objects.create(title='Exit review', exam_type='exit_real', department=self.department,
                                       year=2026, duration_minutes=60)
        Question.objects.create(exam_paper=paper, text='Exit discovery')
        data = self.search('Exit', scope='department')['practice']
        self.assertEqual(data[0]['id'], paper.pk)
        self.assertIsNone(data[0]['course'])

    def test_generated_practice_exams_keep_their_real_type(self):
        paper = ExamPaper.objects.create(title='Generated practice exam', course=self.course,
            exam_type='practice_exam', year=2026, access_level='free', duration_minutes=30)
        Question.objects.create(exam_paper=paper, text='Explain tree traversal')
        rows = self.search('Generated')['practice']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], paper.pk)
        self.assertEqual(rows[0]['exam_type'], 'practice_exam')

    def test_overview_pagination_counts_and_tie_order(self):
        for index in range(24):
            self.add_course('Algorithms extra', f'EX{index}')
        overview = self.search('Algorithms')
        self.assertEqual(len(overview['courses']), 4)
        self.assertFalse(overview['has_more'])
        self.assertEqual(overview['counts']['courses'], 25)
        first = self.search('Algorithms', type='courses')
        second = self.search('Algorithms', type='courses', page=2)
        self.assertEqual(first['courses'][0]['id'], self.course.pk)
        self.assertEqual(len(first['courses']), 20)
        self.assertTrue(first['has_more'])
        self.assertEqual(len(second['courses']), 5)
        self.assertFalse(second['has_more'])
        self.assertEqual(first['resources'], [])
        self.assertEqual(first['counts'], overview['counts'])
        ids = [row['id'] for row in first['courses'] + second['courses']]
        self.assertEqual(ids, sorted(set(ids)))
        self.assertEqual(self.search('Algorithms', type='courses', page=100)['courses'], [])

    def test_invalid_parameters_and_authentication(self):
        for params in ({}, {'q': 'a'}, {'q': '  '}, {'q': '!!'}, {'q': 'a' * 121},
                       {'q': 'xx', 'type': 'bad'}, {'q': 'xx', 'page': 2},
                       {'q': 'xx', 'page': 0}, {'q': 'xx', 'page': 10001},
                       {'q': 'xx', 'course_id': -1}, {'q': 'xx', 'scope': 'bad'}):
            self.assertEqual(self.client.get('/api/search/', params).status_code, 400, params)
        self.client.credentials()
        self.assertEqual(self.client.get('/api/search/', {'q': 'xx'}).status_code, 401)

    def test_search_throttle_is_per_student(self):
        with patch.object(SearchRateThrottle, 'rate', '1/minute'):
            self.assertEqual(self.client.get('/api/search/', {'q': 'stack'}).status_code, 200)
            response = self.client.get('/api/search/', {'q': 'stack'})
            self.assertEqual(response.status_code, 429)
            self.assertIn('Retry-After', response)
            other = Student.objects.create(telegram_id=984002, first_name='Second')
            self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + _generate_jwt(other))
            self.assertEqual(self.client.get('/api/search/', {'q': 'stack'}).status_code, 200)

    def test_query_count_is_bounded_and_questions_not_returned(self):
        with CaptureQueriesContext(connection) as queries:
            self.search()
        self.assertLessEqual(len(queries), 22)
        # A single SQL subquery aggregates text; no Python-side question loading.
        self.assertFalse(any(sql['sql'].startswith('SELECT "quiz_question".') for sql in queries))

    def test_department_boost_does_not_beat_exact_title(self):
        exact = self.add_course('Recursion', 'OUT101', self.other)
        self.add_course('Recursion introduction', 'OWN101')
        self.assertEqual(self.search('Recursion')['courses'][0]['id'], exact.pk)

    def test_resource_and_practice_category_pages(self):
        for index in range(23):
            resource = Resource.objects.create(title=f'Practice notes {index}', file='notes.docx', status='published')
            resource.courses.add(self.course)
            paper = self.add_paper(self.course, f'Practice quiz {index}', year=2000 + index)
            Question.objects.create(exam_paper=paper, text='Useful exercises')
        for category in ('resources', 'practice'):
            first = self.search('CS301', type=category)
            second = self.search('CS301', type=category, page=2)
            self.assertEqual(first['counts'][category], 24)
            self.assertEqual(len(first[category]), 20)
            self.assertEqual(len(second[category]), 4)
            self.assertTrue(first['has_more'])
            self.assertFalse(second['has_more'])
            self.assertFalse({r['id'] for r in first[category]} & {r['id'] for r in second[category]})

    def test_reassignment_and_deletion_leave_no_stale_matches(self):
        self.resource.courses.remove(self.course)
        self.assertEqual(self.search('CS301')['counts']['resources'], 0)
        self.question.delete()
        self.assertEqual(self.search('stack')['counts']['practice'], 0)
        self.course.placements.all().delete()
        self.assertEqual(self.search('Computing')['counts']['courses'], 0)
