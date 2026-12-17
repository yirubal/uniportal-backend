from uuid import uuid4

from django.core.validators import MinValueValidator
from django.db import models
from django.contrib.postgres.indexes import GinIndex
from .scoring import quiz_percentage


class ExamPaper(models.Model):
    TYPE_FINAL      = 'final'
    TYPE_EXIT_REAL  = 'exit_real'
    TYPE_EXIT_MODEL = 'exit_model'
    TYPE_QUIZ       = 'quiz'
    TYPE_PRACTICE   = 'practice_exam'
    TYPE_CHOICES = [
        (TYPE_FINAL,      'Final Exam'),
        (TYPE_EXIT_REAL,  'Exit Exam — Official'),
        (TYPE_EXIT_MODEL, 'Exit Exam — Model'),
        (TYPE_QUIZ,       'Team Quiz'),
        (TYPE_PRACTICE,   'Practice Exam'),
    ]

    ACCESS_FREE    = 'free'
    ACCESS_PREMIUM = 'premium'
    ACCESS_CHOICES = [
        (ACCESS_FREE,    'Free'),
        (ACCESS_PREMIUM, 'Premium'),
    ]

    title = models.CharField(max_length=500)
    course = models.ForeignKey(
        'content.Course',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='exam_papers',
        help_text='Required for Final Exam and Team Quiz. Leave blank for Exit Exams.',
    )
    department = models.ForeignKey(
        'content.Department',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='exam_papers',
        help_text='Required for Exit Exams. Leave blank for Final Exam and Team Quiz.',
    )
    exam_type = models.CharField(max_length=15, choices=TYPE_CHOICES)
    year = models.IntegerField()
    duration_minutes = models.IntegerField(
        null=True,
        blank=True,
        help_text='Exam duration in minutes. Fill in after reviewing the paper.',
    )
    instructions = models.TextField(
        blank=True,
        help_text='Official exam instructions shown to students before simulation starts.',
    )
    access_level = models.CharField(
        max_length=10,
        choices=ACCESS_CHOICES,
        default=ACCESS_PREMIUM,
    )
    is_active = models.BooleanField(default=True)
    source_resource = models.ForeignKey(
        'content.Resource',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='exam_papers',
        help_text='The original resource file this exam was extracted from.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Exam Paper'
        verbose_name_plural = 'Exam Papers'
        ordering = ['-year']
        constraints = [
            models.UniqueConstraint(
                fields=['course', 'department', 'exam_type', 'year'],
                condition=~models.Q(exam_type__in=['quiz', 'practice_exam']),
                name='non_quiz_paper_identity_unique',
                violation_error_message=(
                    'Exam Paper with this Course, Department, Exam type and Year already exists.'
                ),
            ),
        ]

    def __str__(self):
        return f'{self.title} ({self.year})'

    @property
    def total_questions(self):
        if hasattr(self, 'active_question_count'):
            return self.active_question_count
        return self.questions.filter(is_active=True).count()

    @property
    def is_ready(self):
        return self.total_questions > 0 and self.duration_minutes is not None

    @property
    def is_exit_exam(self):
        return self.exam_type in [self.TYPE_EXIT_REAL, self.TYPE_EXIT_MODEL]


class Chapter(models.Model):
    course = models.ForeignKey(
        'content.Course',
        on_delete=models.CASCADE,
        related_name='chapters',
        help_text='Which course this chapter belongs to',
    )
    number = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text='Chapter number within course (1, 2, 3...)',
    )
    title = models.CharField(
        max_length=255,
        help_text='e.g., "Introduction to Entrepreneurship"',
    )
    description = models.TextField(
        blank=True,
        null=True,
        help_text='Learning objectives or summary of chapter',
    )
    icon = models.CharField(
        max_length=10,
        blank=True,
        null=True,
        help_text='Optional emoji or icon, e.g., "📚"',
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text='Display order within course',
    )
    is_active = models.BooleanField(
        default=True,
        help_text='Active chapters are shown to students',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Chapter'
        verbose_name_plural = 'Chapters'
        unique_together = [['course', 'number']]
        ordering = ['course', 'order', 'number']
        indexes = [
            models.Index(fields=['course', 'is_active'], name='chapter_course_active_idx'),
            models.Index(fields=['course', 'number'], name='chapter_course_number_idx'),
        ]

    def __str__(self):
        return f'{self.course.name} - Chapter {self.number}: {self.title}'

    @property
    def question_count(self):
        if hasattr(self, 'active_question_count'):
            return self.active_question_count
        return self.questions.filter(is_active=True).count()


class Question(models.Model):

    # ── Question Types ────────────────────────────────────────────────────────
    TYPE_MCQ        = 'mcq'
    TYPE_TRUE_FALSE = 'true_false'
    TYPE_FILL_BLANK = 'fill_blank'
    TYPE_MATCHING   = 'matching'
    TYPE_ESSAY      = 'essay'
    TYPE_CHOICES = [
        (TYPE_MCQ,        'Multiple Choice'),
        (TYPE_TRUE_FALSE, 'True / False'),
        (TYPE_FILL_BLANK, 'Fill in the Blank'),
        (TYPE_MATCHING,   'Matching'),
        (TYPE_ESSAY,      'Essay / Short Answer'),
    ]

    DIFFICULTY_EASY   = 'easy'
    DIFFICULTY_MEDIUM = 'medium'
    DIFFICULTY_HARD   = 'hard'
    DIFFICULTY_CHOICES = [
        (DIFFICULTY_EASY,   'Easy'),
        (DIFFICULTY_MEDIUM, 'Medium'),
        (DIFFICULTY_HARD,   'Hard'),
    ]

    text = models.TextField()

    question_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        default=TYPE_MCQ,
        help_text=(
            'MCQ: options A–F with correct_option. '
            'True/False: option_a=True, option_b=False. '
            'Fill blank: correct_option holds the answer text. '
            'Matching: each option is a "Term → Answer" pair. '
            'Essay: no options, open-ended answer.'
        ),
    )

    exam_paper = models.ForeignKey(
        ExamPaper,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='questions',
        help_text='Every question must be assigned to an exam paper.',
    )
    chapter = models.ForeignKey(
        Chapter,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='questions',
        help_text='Which chapter this question belongs to',
    )

    # Options — interpretation depends on question_type (see help_text above)
    option_a = models.CharField(max_length=500, blank=True)
    option_b = models.CharField(max_length=500, blank=True)
    option_c = models.CharField(max_length=500, blank=True)
    option_d = models.CharField(max_length=500, blank=True)
    option_e = models.CharField(
        max_length=500,
        blank=True,
        help_text='5th MCQ option only. Leave blank for other question types.',
    )
    option_f = models.CharField(
        max_length=500,
        blank=True,
        default='',
        help_text='Optional 6th MCQ choice. Leave blank when there is no option F.',
    )
    correct_option = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            'MCQ: single letter a–f. True/False: a or b. '
            'Fill blank: the correct answer text. '
            'Matching/Essay: leave blank.'
        ),
    )
    explanation = models.TextField(
        blank=True,
        help_text='Explanation shown to students after answering in practice mode.',
    )
    difficulty = models.CharField(
        max_length=10,
        choices=DIFFICULTY_CHOICES,
        default=DIFFICULTY_MEDIUM,
    )
    year_source = models.CharField(
        max_length=10,
        blank=True,
        help_text='Year this question appeared e.g. 2022',
    )
    topic_tags = models.JSONField(
        default=list,
        blank=True,
        help_text='Granular topics, not chapters. E.g. ["arrays", "sorting"]',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    source_extraction = models.ForeignKey('bot.QuestionExtraction', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='draft_questions', editable=False)
    source_quote = models.TextField(blank=True, editable=False,
        help_text='Source excerpt supporting an AI-generated question. Verify the answer against the source.')

    class Meta:
        verbose_name = 'Question'
        verbose_name_plural = 'Questions'
        ordering = ['exam_paper', 'id']
        indexes = [GinIndex(fields=['topic_tags'], opclasses=['jsonb_path_ops'],
                            condition=models.Q(is_active=True), name='question_active_tags_gin')]

    def __str__(self):
        return f'[{self.get_question_type_display()}] {self.text[:80]}'

    # ── Type helpers ──────────────────────────────────────────────────────────

    @property
    def is_mcq(self):
        return self.question_type == self.TYPE_MCQ

    @property
    def is_true_false(self):
        return self.question_type == self.TYPE_TRUE_FALSE

    @property
    def is_fill_blank(self):
        return self.question_type == self.TYPE_FILL_BLANK

    @property
    def is_matching(self):
        return self.question_type == self.TYPE_MATCHING

    @property
    def is_essay(self):
        return self.question_type == self.TYPE_ESSAY

    @property
    def is_auto_gradable(self):
        return self.question_type in (self.TYPE_MCQ, self.TYPE_TRUE_FALSE, self.TYPE_FILL_BLANK)

    @property
    def has_five_options(self):
        return bool(self.option_e) and not self.option_f and self.question_type == self.TYPE_MCQ

    @property
    def available_options(self):
        """Returns populated options dict. Only meaningful for MCQ, true_false, matching."""
        if self.question_type in (self.TYPE_ESSAY, self.TYPE_FILL_BLANK):
            return {}
        options = {'a': self.option_a, 'b': self.option_b}
        if self.question_type in (self.TYPE_MCQ, self.TYPE_MATCHING):
            options['c'] = self.option_c
            options['d'] = self.option_d
            if self.option_e:
                options['e'] = self.option_e
            if self.option_f:
                options['f'] = self.option_f
        return {k: v for k, v in options.items() if v}

    # ── Shortcuts through exam_paper ──────────────────────────────────────────
    # department, course, access_level are not stored on Question directly.
    # Always access them via the exam paper.

    @property
    def department(self):
        return self.exam_paper.department if self.exam_paper else None

    @property
    def course(self):
        return self.exam_paper.course if self.exam_paper else None

    @property
    def access_level(self):
        return self.exam_paper.access_level if self.exam_paper else None


class QuizAttempt(models.Model):
    MODE_PRACTICE   = 'practice'
    MODE_SIMULATION = 'simulation'
    MODE_TOPIC      = 'topic'
    MODE_SELECTIVE  = 'selective'
    MODE_CHOICES = [
        (MODE_PRACTICE,   'Practice'),
        (MODE_SIMULATION, 'Simulation'),
        (MODE_TOPIC,      'Topic'),
        (MODE_SELECTIVE,  'Selective Practice'),
    ]

    student = models.ForeignKey(
        'accounts.Student',
        on_delete=models.CASCADE,
        related_name='quiz_attempts',
        db_index=False,
    )
    exam_paper = models.ForeignKey(
        ExamPaper,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='attempts',
        help_text='For exit exam and final exam attempts.',
    )
    course = models.ForeignKey(
        'content.Course',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='quiz_attempts',
        help_text='For team quiz attempts.',
    )
    department = models.ForeignKey(
        'content.Department',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='quiz_attempts',
        help_text='For department-level quiz attempts.',
    )
    score = models.IntegerField()
    total_questions = models.IntegerField()
    gradable_total = models.PositiveIntegerField(null=True, blank=True)
    pending_count = models.PositiveIntegerField(default=0)
    answers = models.JSONField(
        default=dict,
        help_text='Format: {question_id: selected_option} e.g. {"12": "a", "13": "c"}',
    )
    detailed_answers = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            'Detailed per-question answer feedback keyed by question id. '
            'Includes selected answer, correct answer, options, explanation, '
            'topic tags, and correctness metadata.'
        ),
    )
    selected_topics = models.JSONField(
        default=list,
        blank=True,
        help_text='Topics selected for this attempt e.g. ["Chapter 1", "Loops"]',
    )
    mode = models.CharField(
        max_length=15,
        choices=MODE_CHOICES,
        default=MODE_PRACTICE,
    )
    completed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Quiz Attempt'
        verbose_name_plural = 'Quiz Attempts'
        ordering = ['-completed_at']
        indexes = [models.Index(fields=['student', '-completed_at', '-id'], name='attempt_student_recent_idx')]

    def __str__(self):
        return f'{self.student} — {self.score}/{self.total_questions} ({self.mode})'

    @property
    def percentage(self):
        denominator = self.total_questions if self.gradable_total is None else self.gradable_total
        return quiz_percentage(self.score, denominator)

    @property
    def passed(self):
        return self.percentage >= 50


class QuizSimulation(models.Model):
    """One issued paper snapshot; completion creates one ordinary QuizAttempt."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    student = models.ForeignKey('accounts.Student', on_delete=models.CASCADE)
    exam_paper = models.ForeignKey(ExamPaper, on_delete=models.CASCADE)
    question_snapshot = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    attempt = models.OneToOneField(QuizAttempt, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        indexes = [models.Index(fields=['student', 'exam_paper', 'expires_at'], name='simulation_student_paper_idx')]
