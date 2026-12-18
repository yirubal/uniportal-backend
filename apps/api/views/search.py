"""Authenticated unified discovery for the student search screen."""
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from ..permissions import IsTelegramAuthenticated
from ..search import catalog_documents, course_results, normalize, search_page, results, scope_rows, visible_courses
from ..throttles import SearchRateThrottle


class SearchInputSerializer(serializers.Serializer):
    q = serializers.CharField(max_length=120, required=False, default='', allow_blank=True)
    type = serializers.ChoiceField(choices=('all', 'courses', 'resources', 'practice'), default='all')
    scope = serializers.ChoiceField(choices=('all', 'department'), default='all')
    course_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)

    def validate(self, data):
        query = normalize(data['q'])
        if not data.get('course_id') and len(query) < 2:
            raise serializers.ValidationError({'q': 'Enter at least two searchable characters.'})
        if len(query.split()) > 12:
            raise serializers.ValidationError({'q': 'Use at most 12 search terms.'})
        if data['type'] == 'all' and data['page'] != 1:
            raise serializers.ValidationError({'page': 'Overview search only supports page 1.'})
        return data


class SearchView(APIView):
    permission_classes = [IsTelegramAuthenticated]
    throttle_classes = [SearchRateThrottle]

    def get_authenticate_header(self, request):
        return 'Bearer'

    def permission_denied(self, request, message=None, code=None):
        if not getattr(request, 'student', None):
            raise NotAuthenticated()
        return super().permission_denied(request, message, code)

    def get(self, request):
        inputs = SearchInputSerializer(data=request.query_params)
        inputs.is_valid(raise_exception=True)
        params = inputs.validated_data
        student = request.student
        department = student.preferred_department_id if params['scope'] == 'department' else None
        if params['scope'] == 'department' and not department:
            raise ValidationError({'scope': 'Save your department in your profile first.'})
        course_id = params.get('course_id')
        course = None
        if course_id:
            available = scope_rows(visible_courses(), 'courses', department, course_id)
            metadata = course_results(available)
            if not metadata:
                raise NotFound('Course not found.')
            course = metadata[0]
        payload = {'counts': {}, 'courses': [], 'resources': [], 'practice': [],
                   'course': course, 'page': params['page'], 'has_more': False}
        for category in ('courses', 'resources', 'practice'):
            rows = scope_rows(catalog_documents(category), category, department, course_id)
            requested = params['type'] in ('all', category)
            offset = 0 if params['type'] == 'all' else (params['page'] - 1) * 20
            limit = (4 if params['type'] == 'all' else 20) if requested else 0
            count, rows = search_page(rows, params['q'], student.preferred_department_id, category, offset, limit)
            payload['counts'][category] = count
            if not requested:
                continue
            payload[category] = results(rows, category, student)
            if params['type'] != 'all':
                payload['has_more'] = offset + limit < count
        return Response(payload)
