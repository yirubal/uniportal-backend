import json
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.content.models import Course, CoursePlacement, Department, FileInbox, Resource
from apps.quiz.models import Chapter, ExamPaper, Question

from . import tools
from .views import INTERNAL_ERROR, INVALID_PARAMS, METHOD_NOT_FOUND, PARSE_ERROR, INVALID_REQUEST

TOKEN = 'k7Qz' * 16          # 64 characters
WRONG_TOKEN = 'w3Xy' * 16
EXPECTED_TOOLS = {
    'list_departments', 'list_courses', 'get_course', 'list_resources', 'get_resource_text',
    'get_download_url', 'search_resources', 'list_exam_papers', 'get_exam_paper',
    'list_chapters', 'list_inbox',
}


@override_settings(MCP_TOKEN=TOKEN)
class McpTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='Computer Science', level='undergraduate')
        cls.course = Course.objects.create(code='CS101', name='Intro to Programming')
        cls.other_course = Course.objects.create(code='MA101', name='Calculus I')
        CoursePlacement.objects.create(course=cls.course, department=cls.dept,
                                       program='regular', year=1, period=1)
        cls.chapter = Chapter.objects.create(course=cls.course, number=1, title='Basics', order=1)
        cls.resource = Resource.objects.create(
            title='Lecture 1', file='resources/2026/01/l1.pdf', file_type='lecture_note',
            source='notes', access_level='free', status=Resource.STATUS_PUBLISHED,
            extracted_text='Variables store values. Loops repeat code.',
        )
        cls.resource.courses.add(cls.course)
        cls.pending = Resource.objects.create(
            title='Pending worksheet', file='resources/2026/01/w.pdf', file_type='worksheet',
            status=Resource.STATUS_PENDING,
        )
        cls.pending.courses.add(cls.course)
        cls.paper = ExamPaper.objects.create(
            title='Final 2022', course=cls.course, exam_type='final', year=2022, duration_minutes=120,
        )
        cls.question = Question.objects.create(
            text='What is a variable?', exam_paper=cls.paper, chapter=cls.chapter,
            question_type='mcq', option_a='A name', option_b='A loop', option_c='A file',
            option_d='A class', correct_option='a', explanation='A variable names a value.',
            difficulty='easy', topic_tags=['variables'],
        )
        Question.objects.create(
            text='Draft question', exam_paper=cls.paper, chapter=cls.chapter,
            question_type='mcq', option_a='x', option_b='y', correct_option='b', is_active=False,
        )
        cls.inbox = FileInbox.objects.create(
            original_filename='scan.pdf', telegram_message_id=1, posted_date=timezone.now(),
            processing_status=FileInbox.STATUS_PROCESSED, extracted_text='abc',
            assigned_resource=cls.resource,
        )

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.url = f'/mcp/{TOKEN}/'

    def post_raw(self, body, url=None, **extra):
        data = body if isinstance(body, str) else json.dumps(body)
        return self.client.post(url or self.url, data=data, content_type='application/json', **extra)

    def rpc(self, method, params=None, msg_id=1, **extra):
        body = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
        if params is not None:
            body['params'] = params
        return self.post_raw(body, **extra)

    def call(self, name, arguments=None):
        response = self.rpc('tools/call', {'name': name, 'arguments': arguments or {}})
        self.assertEqual(response.status_code, 200)
        return response.json()['result']

    def payload(self, name, arguments=None):
        result = self.call(name, arguments)
        self.assertFalse(result['isError'], result['content'][0]['text'])
        return json.loads(result['content'][0]['text'])

    def tool_error(self, name, arguments=None):
        body = self.rpc('tools/call', {'name': name, 'arguments': arguments or {}}).json()
        self.assertNotIn('error', body)
        self.assertTrue(body['result']['isError'])
        return body['result']['content'][0]['text']


class AuthTests(McpTestCase):
    def test_token_unset_returns_404(self):
        with self.settings(MCP_TOKEN=''):
            response = self.rpc('ping')
        self.assertEqual(response.status_code, 404)

    def test_short_token_disables_endpoint(self):
        with self.settings(MCP_TOKEN='too-short'):
            response = self.rpc('ping', url='/mcp/too-short/')
        self.assertEqual(response.status_code, 404)

    def test_wrong_path_token_returns_404_and_empty_body(self):
        response = self.rpc('ping', url=f'/mcp/{WRONG_TOKEN}/')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.content, b'')

    def test_right_path_token_is_accepted(self):
        response = self.rpc('ping')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], {})

    def test_bearer_token_is_accepted(self):
        response = self.rpc('ping', url=f'/mcp/{WRONG_TOKEN}/', HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.status_code, 200)

    def test_wrong_bearer_token_returns_404(self):
        response = self.rpc('ping', url=f'/mcp/{WRONG_TOKEN}/', HTTP_AUTHORIZATION=f'Bearer {WRONG_TOKEN}')
        self.assertEqual(response.status_code, 404)

    def test_get_and_delete_return_405_when_authorised(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.delete(self.url).status_code, 405)

    def test_get_with_wrong_token_returns_404_not_405(self):
        self.assertEqual(self.client.get(f'/mcp/{WRONG_TOKEN}/').status_code, 404)

    def test_rate_limit_returns_429(self):
        with self.settings(MCP_RATE_LIMIT_PER_MINUTE=3):
            statuses = [self.rpc('ping').status_code for _ in range(4)]
        self.assertEqual(statuses, [200, 200, 200, 429])

    def test_token_never_appears_in_logs(self):
        with self.assertLogs('apps.mcp', level='DEBUG') as captured:
            self.rpc('ping')
            self.rpc('tools/call', {'name': 'list_departments', 'arguments': {}})
            self.rpc('ping', url=f'/mcp/{WRONG_TOKEN}/')
        output = '\n'.join(captured.output)
        self.assertIn('mcp method=ping', output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(WRONG_TOKEN, output)
        self.assertNotIn('/mcp/', output)


class ProtocolTests(McpTestCase):
    def test_initialize_accepts_both_url_formats_without_redirect(self):
        for suffix in ('', '/'):
            for bearer in (False, True):
                with self.subTest(suffix=suffix, bearer=bearer):
                    path_token = 'bearer' if bearer else TOKEN
                    headers = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN}'} if bearer else {}
                    response = self.rpc('initialize', {'protocolVersion': '2025-06-18'},
                                        url=f'/mcp/{path_token}{suffix}', **headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn('Location', response)
                    self.assertEqual(response.json()['result']['protocolVersion'], '2025-06-18')

    def test_slashless_endpoint_preserves_auth_and_method_restrictions(self):
        self.assertEqual(self.rpc('ping', url=f'/mcp/{WRONG_TOKEN}').status_code, 404)
        with self.settings(MCP_TOKEN=''):
            self.assertEqual(self.rpc('ping', url=f'/mcp/{TOKEN}').status_code, 404)
        for method in ('get', 'delete'):
            response = getattr(self.client, method)(f'/mcp/{TOKEN}')
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response['Allow'], 'POST')

    def test_initialize_defaults_to_latest_version(self):
        result = self.rpc('initialize', {'protocolVersion': '2099-01-01'}).json()['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertEqual(result['capabilities'], {'tools': {'listChanged': False}})
        self.assertEqual(result['serverInfo'], {'name': 'uniportal', 'version': '0.1.0'})
        self.assertTrue(result['instructions'])

    def test_initialize_echoes_supported_older_version(self):
        result = self.rpc('initialize', {'protocolVersion': '2025-03-26'}).json()['result']
        self.assertEqual(result['protocolVersion'], '2025-03-26')

    def test_content_type_is_json(self):
        response = self.rpc('ping')
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_notification_returns_202_with_empty_body(self):
        response = self.post_raw({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b'')

    def test_unknown_notification_also_returns_202(self):
        response = self.post_raw({'jsonrpc': '2.0', 'method': 'notifications/whatever'})
        self.assertEqual(response.status_code, 202)

    def test_unknown_method_returns_method_not_found(self):
        error = self.rpc('resources/list').json()['error']
        self.assertEqual(error['code'], METHOD_NOT_FOUND)

    def test_batch_is_rejected(self):
        response = self.post_raw([{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], INVALID_REQUEST)

    def test_malformed_json_returns_parse_error(self):
        response = self.post_raw('{not json')
        self.assertEqual(response.json()['error']['code'], PARSE_ERROR)

    def test_tools_list_has_all_read_only_tools(self):
        tool_list = self.rpc('tools/list').json()['result']['tools']
        self.assertEqual({tool['name'] for tool in tool_list}, EXPECTED_TOOLS)
        for tool in tool_list:
            self.assertEqual(tool['inputSchema']['type'], 'object')
            self.assertEqual(tool['annotations'], {'readOnlyHint': True})
            self.assertIn('description', tool)
            self.assertNotIn('handler', tool)

    def test_unknown_tool_is_a_protocol_error(self):
        error = self.rpc('tools/call', {'name': 'delete_everything', 'arguments': {}}).json()['error']
        self.assertEqual(error['code'], INVALID_PARAMS)

    def test_tool_failure_is_iserror_not_jsonrpc_error(self):
        body = self.rpc('tools/call', {'name': 'get_course', 'arguments': {'code': 'ZZ999'}}).json()
        self.assertNotIn('error', body)
        self.assertTrue(body['result']['isError'])
        self.assertIn('not found', body['result']['content'][0]['text'])

    def test_unexpected_tool_exception_is_generic(self):
        with patch.object(tools, 'call_tool', side_effect=RuntimeError('secret detail')):
            result = self.call('list_departments')
        self.assertTrue(result['isError'])
        self.assertNotIn('secret detail', result['content'][0]['text'])

    def test_unexpected_dispatch_exception_is_internal_error(self):
        with patch('apps.mcp.views._dispatch', side_effect=RuntimeError('boom')):
            error = self.rpc('ping').json()['error']
        self.assertEqual(error['code'], INTERNAL_ERROR)

    def test_bad_params_shape_is_rejected(self):
        error = self.rpc('tools/call', ['not', 'an', 'object']).json()['error']
        self.assertEqual(error['code'], INVALID_PARAMS)


class ToolHappyPathTests(McpTestCase):
    def test_list_departments(self):
        payload = self.payload('list_departments')
        self.assertEqual(payload['items'], [{'id': self.dept.id, 'name': 'Computer Science', 'level': 'undergraduate'}])
        self.assertEqual(payload['total'], 1)

    def test_list_courses_filters_on_same_placement(self):
        payload = self.payload('list_courses', {'department_id': self.dept.id, 'year': 1, 'period': 1})
        self.assertEqual([c['code'] for c in payload['items']], ['CS101'])
        placement = payload['items'][0]['placements'][0]
        self.assertEqual(placement['program'], 'regular')
        self.assertEqual(placement['year'], 1)

        mismatch = self.payload('list_courses', {'department_id': self.dept.id, 'year': 2})
        self.assertEqual(mismatch['items'], [])

    def test_list_courses_query(self):
        payload = self.payload('list_courses', {'query': 'calc'})
        self.assertEqual([c['code'] for c in payload['items']], ['MA101'])

    def test_get_course_counts(self):
        payload = self.payload('get_course', {'code': 'cs101'})
        self.assertEqual(payload['code'], 'CS101')
        self.assertEqual(payload['counts'], {
            'resources_published': 1, 'chapters': 1, 'exam_papers': 1, 'questions': 1,
        })
        self.assertEqual(len(payload['placements']), 1)

    def test_list_resources_defaults_to_published_without_text(self):
        payload = self.payload('list_resources', {'course_code': 'CS101'})
        self.assertEqual([r['id'] for r in payload['items']], [self.resource.id])
        item = payload['items'][0]
        self.assertTrue(item['has_text'])
        self.assertEqual(item['text_length'], len(self.resource.extracted_text))
        self.assertNotIn('extracted_text', item)

    def test_list_resources_status_filter(self):
        payload = self.payload('list_resources', {'course_code': 'CS101', 'status': 'pending'})
        self.assertEqual([r['id'] for r in payload['items']], [self.pending.id])
        self.assertFalse(payload['items'][0]['has_text'])

    def test_get_resource_text_slices_and_reports_next_offset(self):
        payload = self.payload('get_resource_text', {'resource_id': self.resource.id, 'offset': 0, 'limit': 10})
        self.assertEqual(payload['text'], self.resource.extracted_text[:10])
        self.assertEqual(payload['total_length'], len(self.resource.extracted_text))
        self.assertEqual(payload['next_offset'], 10)

        last = self.payload('get_resource_text', {'resource_id': self.resource.id, 'offset': 10, 'limit': 1000})
        self.assertIsNone(last['next_offset'])

    def test_get_download_url_uses_shared_helper(self):
        with patch.object(tools, '_uses_r2', return_value=True), \
                patch.object(tools, 'resource_file_url', return_value='https://r2.example/signed') as signer:
            payload = self.payload('get_download_url', {'resource_id': self.resource.id})
        self.assertEqual(payload['url'], 'https://r2.example/signed')
        self.assertEqual(payload['file_name'], 'l1.pdf')
        self.assertEqual(payload['expires_in_seconds'], 900)
        signer.assert_called_once()

    def test_get_download_url_refuses_local_storage(self):
        text = self.tool_error('get_download_url', {'resource_id': self.resource.id})
        self.assertIn('Cloudflare R2', text)

    def test_search_resources_snippet(self):
        payload = self.payload('search_resources', {'query': 'loops', 'course_code': 'CS101'})
        self.assertEqual([r['id'] for r in payload['items']], [self.resource.id])
        self.assertEqual(payload['items'][0]['course_codes'], ['CS101'])
        self.assertIn('Loops repeat code.', payload['items'][0]['snippet'])

    def test_search_snippet_is_bounded(self):
        long_text = ('filler ' * 200) + 'needle' + (' filler' * 200)
        resource = Resource.objects.create(title='Long', file='resources/x.pdf', file_type='module',
                                           status=Resource.STATUS_PUBLISHED, extracted_text=long_text)
        payload = self.payload('search_resources', {'query': 'needle'})
        hit = next(r for r in payload['items'] if r['id'] == resource.id)
        self.assertLessEqual(len(hit['snippet']), 300)
        self.assertIn('needle', hit['snippet'])

    def test_list_exam_papers_counts_active_questions(self):
        payload = self.payload('list_exam_papers', {'course_code': 'CS101'})
        self.assertEqual(payload['items'][0]['question_count'], 1)
        self.assertEqual(payload['items'][0]['year'], 2022)

    def test_get_exam_paper_includes_answers_by_default(self):
        payload = self.payload('get_exam_paper', {'paper_id': self.paper.id})
        question = next(q for q in payload['questions']['items'] if q['id'] == self.question.id)
        self.assertEqual(question['correct_option'], 'a')
        self.assertEqual(question['explanation'], 'A variable names a value.')
        self.assertEqual(question['chapter'], {'number': 1, 'title': 'Basics'})
        self.assertEqual(question['options']['a'], 'A name')
        self.assertEqual(question['difficulty'], 'easy')

    def test_get_exam_paper_can_hide_answers(self):
        payload = self.payload('get_exam_paper', {'paper_id': self.paper.id, 'include_answers': False})
        for question in payload['questions']['items']:
            self.assertNotIn('correct_option', question)
            self.assertNotIn('explanation', question)

    def test_list_chapters(self):
        payload = self.payload('list_chapters', {'course_code': 'CS101'})
        self.assertEqual(payload['items'][0]['number'], 1)
        self.assertEqual(payload['items'][0]['title'], 'Basics')
        self.assertEqual(payload['items'][0]['question_count'], 1)

    def test_list_inbox(self):
        payload = self.payload('list_inbox', {'status': 'processed'})
        self.assertEqual(payload['total'], 1)
        item = payload['items'][0]
        self.assertEqual(item['file_name'], 'scan.pdf')
        self.assertTrue(item['has_text'])
        self.assertEqual(item['assigned_resource_id'], self.resource.id)


class ToolNotFoundTests(McpTestCase):
    def test_get_course_not_found(self):
        self.assertIn('not found', self.tool_error('get_course', {'code': 'ZZ999'}))

    def test_list_resources_course_not_found(self):
        self.assertIn('not found', self.tool_error('list_resources', {'course_code': 'ZZ999'}))

    def test_get_resource_text_not_found(self):
        self.assertIn('not found', self.tool_error('get_resource_text', {'resource_id': 999999}))

    def test_get_download_url_not_found(self):
        self.assertIn('not found', self.tool_error('get_download_url', {'resource_id': 999999}))

    def test_search_course_not_found(self):
        self.assertIn('not found', self.tool_error('search_resources', {'query': 'x', 'course_code': 'ZZ999'}))

    def test_list_exam_papers_course_not_found(self):
        self.assertIn('not found', self.tool_error('list_exam_papers', {'course_code': 'ZZ999'}))

    def test_get_exam_paper_not_found(self):
        self.assertIn('not found', self.tool_error('get_exam_paper', {'paper_id': 999999}))

    def test_list_chapters_course_not_found(self):
        self.assertIn('not found', self.tool_error('list_chapters', {'course_code': 'ZZ999'}))

    def test_bad_input_is_reported_as_tool_error(self):
        self.assertIn('status must be one of', self.tool_error('list_inbox', {'status': 'bogus'}))
        self.assertIn('Unknown argument', self.tool_error('list_departments', {'surprise': 1}))
        self.assertIn('per_page must be at most 50',
                      self.tool_error('list_departments', {'per_page': 51}))


class ReadOnlyTests(McpTestCase):
    def test_no_tool_writes_to_the_database(self):
        calls = [
            ('list_departments', {}),
            ('list_courses', {'department_id': self.dept.id}),
            ('get_course', {'code': 'CS101'}),
            ('list_resources', {'course_code': 'CS101', 'status': 'pending'}),
            ('get_resource_text', {'resource_id': self.resource.id}),
            ('search_resources', {'query': 'loops'}),
            ('list_exam_papers', {'course_code': 'CS101'}),
            ('get_exam_paper', {'paper_id': self.paper.id}),
            ('list_chapters', {'course_code': 'CS101'}),
            ('list_inbox', {}),
        ]
        with CaptureQueriesContext(connection) as context:
            for name, arguments in calls:
                self.assertFalse(self.call(name, arguments)['isError'], name)
            with patch.object(tools, '_uses_r2', return_value=True), \
                    patch.object(tools, 'resource_file_url', return_value='https://r2.example/signed'):
                self.assertFalse(self.call('get_download_url', {'resource_id': self.resource.id})['isError'])
        self.assertGreater(len(context.captured_queries), 0)
        for query in context.captured_queries:
            statement = query['sql'].lstrip().upper()
            self.assertFalse(
                statement.startswith(('INSERT', 'UPDATE', 'DELETE')),
                f'Write attempted: {query["sql"][:120]}',
            )
