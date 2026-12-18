"""Synthetic search benchmark. Uses/destroys Django's test database only.

Run against a disposable local PostgreSQL instance with no competing test run:
DATABASE_URL=postgresql://... python scripts/benchmark_search.py /tmp/search.json
"""
import os, sys, time, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings.test'
if not os.environ.get('DATABASE_URL'):
    raise SystemExit('Set DATABASE_URL to a disposable local PostgreSQL database; never production.')
import django
django.setup()
from django.test.utils import setup_test_environment, setup_databases, teardown_databases
from django.db import connection
from rest_framework.test import APIClient
from apps.api.views import _generate_jwt
from apps.accounts.models import Student
from apps.content.models import Course, CoursePlacement, Resource, Department
from apps.quiz.models import ExamPaper, Question
from apps.api.search import catalog_documents, search_page
setup_test_environment()
old = setup_databases(verbosity=0, interactive=False)
try:
    dept = Department.objects.create(name='Benchmark department')
    courses = Course.objects.bulk_create([Course(name=f'Course algorithms {i}', code=f'CS{i:03}') for i in range(117)])
    CoursePlacement.objects.bulk_create([CoursePlacement(course=c, department=dept, year=1, period=1, program='regular') for c in courses])
    resources = Resource.objects.bulk_create([Resource(title=f'Recursion worksheet {i}', file='notes.pdf', status='published') for i in range(585)])
    Resource.courses.through.objects.bulk_create([Resource.courses.through(resource=r, course=courses[i %117]) for i,r in enumerate(resources)])
    papers = ExamPaper.objects.bulk_create([ExamPaper(title=f'Practice review {i}', course=courses[i%117], exam_type='quiz', year=2000+i//117, duration_minutes=30) for i in range(585)])
    Question.objects.bulk_create([Question(exam_paper=p, text=f'Explain recursion and stacks for a tree traversal in exercise {i}. '+ 'A function calls itself on a smaller input. '*8, topic_tags=['Trees', 'Algorithms']) for p in papers for i in range(20)], batch_size=500)
    student = Student.objects.create(telegram_id=985000, first_name='Benchmark', preferred_department=dept)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + _generate_jwt(student))
    output = {'catalog': {'courses':117,'resources':585,'papers':585,'questions':11700}, 'measurements':[]}
    with connection.cursor() as cursor: cursor.execute('ANALYZE')
    for query in ['CS001','recursion','recusrion','tree traversal','noexistentword']:
        durations=[]
        for _ in range(3):
            start=time.perf_counter()
            response=client.get('/api/search/', {'q':query})
            durations.append(round((time.perf_counter()-start)*1000,1))
            assert response.status_code ==200, response.data
        output['measurements'].append({'q':query,'ms':durations,'counts':response.data['counts']})
        print(json.dumps(output['measurements'][-1]), flush=True)
    captured = []
    def capture(execute, sql, params, many, context):
        captured.append((sql, params))
        return execute(sql, params, many, context)
    with connection.execute_wrapper(capture):
        search_page(catalog_documents('practice'), 'recursion', dept.pk, 'practice', 0, 4)
    with connection.cursor() as cursor:
        cursor.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + captured[0][0], captured[0][1])
        plan = cursor.fetchone()[0][0]
    def summarize(node):
        return {key: node[key] for key in ('Node Type', 'Relation Name', 'Index Name',
                'Actual Total Time', 'Actual Loops', 'Actual Rows') if key in node} | {
                'Plans': [summarize(child) for child in node.get('Plans', [])]}
    output['practice_plan'] = {'planning_ms': plan['Planning Time'], 'execution_ms': plan['Execution Time'],
                               'tree': summarize(plan['Plan'])}
    target = sys.argv[1] if len(sys.argv) > 1 else '/tmp/uniportal-search-benchmark.json'
    with open(target, 'w') as f: json.dump(output, f, indent=2)
finally:
    teardown_databases(old, verbosity=0)
