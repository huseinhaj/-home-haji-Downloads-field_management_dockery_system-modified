"""
Curriculum app views — standalone Scheme of Work, Lesson Plan & Logbook.
Uses models from field_app but provides its own views, templates, and URLs.
"""
import json
import os
import re
import threading
from io import BytesIO
from datetime import date, datetime, timedelta

from functools import wraps

from django.contrib import messages
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponseRedirect


def _is_curriculum_user(user):
    """Return True if the user is a field_app.CustomUser (curriculum user).
    Rejects Results TeacherAccount instances that share the same session."""
    from field_app.models import CustomUser
    return isinstance(user, CustomUser)


def curriculum_login_required(view_func=None, redirect_field_name=REDIRECT_FIELD_NAME, login_url=None):
    """Like Django's @login_required, but ONLY authenticates CustomUser instances.

    When a Results TeacherAccount is logged in via the same session, Django's
    default @login_required sees ``request.user.is_authenticated == True``
    (because TeacherAccount extends AbstractBaseUser).  This confuses
    curriculum views that expect a ``field_app.CustomUser`` linked to a
    ``StudentTeacher`` record.

    This decorator wraps Django's ``login_required`` AND rejects any user
    that is NOT a ``CustomUser`` — treating them as anonymous so the
    curriculum login/registration flow works correctly.
    """
    from field_app.models import CustomUser

    actual_login_url = login_url or 'curriculum:landing'

    def decorator(view_func):
        @wraps(view_func)
        @login_required(login_url=actual_login_url, redirect_field_name=redirect_field_name)
        def _wrapped(request, *args, **kwargs):
            user = request.user
            # Allow only CustomUser (field_app) — reject TeacherAccount (results)
            if not isinstance(user, CustomUser):
                # Treat as not logged in for curriculum purposes
                from django.contrib.auth import logout as django_logout
                # Save TLM session before logout (it's curriculum-specific)
                tlm_id = request.session.get('tlm_teacher_id')
                backend = request.session.get('_auth_user_backend', '')
                if 'results' in str(backend).lower():
                    # Only clear the Django auth keys, keep curriculum session
                    for k in ('_auth_user_id', '_auth_user_backend', '_auth_user_hash'):
                        request.session.pop(k, None)
                # If no TLM teacher either, redirect to curriculum landing
                if not tlm_id:
                    return HttpResponseRedirect(actual_login_url)
            return view_func(request, *args, **kwargs)
        return _wrapped
    if view_func:
        return decorator(view_func)
    return decorator
from django.db.models import Q
from django.db.utils import IntegrityError
from django.db import connection as _db_conn
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from django.contrib.auth import logout as django_logout


from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable, PageBreak
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# Handwriting fonts — several styles so different teachers/documents look different.
_HANDWRITING_FONTS = [
    ('Caveat', 'Caveat-Bold', 'Caveat-Regular.ttf', 'Caveat-Bold.ttf'),
    ('PatrickHand', 'PatrickHand', 'PatrickHand-Regular.ttf', None),
    ('Kalam', 'Kalam', 'Kalam-Regular.ttf', None),
    ('ShadowsIntoLight', 'ShadowsIntoLight', 'ShadowsIntoLight-Regular.ttf', None),
    ('GloriaHallelujah', 'GloriaHallelujah', 'GloriaHallelujah-Regular.ttf', None),
    ('PlaypenSans', 'PlaypenSans', 'PlaypenSans.ttf', None),
]
try:
    for _name, _bold, _reg_file, _bold_file in _HANDWRITING_FONTS:
        try:
            _reg_path = os.path.join(os.path.dirname(__file__), 'static', 'curriculum', 'fonts', _reg_file)
            if os.path.exists(_reg_path):
                pdfmetrics.registerFont(TTFont(_name, _reg_path))
            if _bold_file:
                _bold_path = os.path.join(os.path.dirname(__file__), 'static', 'curriculum', 'fonts', _bold_file)
                if os.path.exists(_bold_path):
                    pdfmetrics.registerFont(TTFont(_bold, _bold_path))
        except Exception:
            # Skip a broken/invalid font file without aborting the rest.
            continue
except Exception:
    pass

# Back-compat aliases (default)
_HANDWRITING_FONT = 'Caveat'
_HANDWRITING_FONT_BOLD = 'Caveat-Bold'

import math as _hw_math

class _HandwrittenTable(Table):
    """Table variant whose grid lines are drawn with a slight hand-drawn wobble."""
    _hw_wobble = 0.0
    _hw_phase = 0.0

    def _drawLines(self):
        if not getattr(self, '_hw_wobble', 0):
            return super()._drawLines()
        orig_line = self.canv.line
        amp = float(self._hw_wobble)
        phase_seed = float(getattr(self, '_hw_phase', 0.0))

        def wavy_line(x0, y0, x1, y1):
            dx = x1 - x0
            dy = y1 - y0
            length = _hw_math.hypot(dx, dy)
            if length < 1.5:
                orig_line(x0, y0, x1, y1)
                return
            steps = max(4, min(24, int(length / 6)))
            inv = 1.0 / length
            px = -dy * inv
            py = dx * inv
            phase = (x0 * 0.013 + y0 * 0.029 + x1 * 0.017 + y1 * 0.023 + phase_seed)
            px0, py0 = x0, y0
            for i in range(1, steps + 1):
                t = i / steps
                x = x0 + dx * t
                y = y0 + dy * t
                env = _hw_math.sin(t * _hw_math.pi)
                w = amp * env * _hw_math.sin(t * length * 0.28 + phase)
                nx = x + px * w
                ny = y + py * w
                orig_line(px0, py0, nx, ny)
                px0, py0 = nx, ny

        self.canv.line = wavy_line
        try:
            super()._drawLines()
        finally:
            self.canv.line = orig_line

# Use the wobbly table everywhere; wobble is 0 unless handwritten mode is on.
Table = _HandwrittenTable

# Convenience flag: is at least one handwriting font actually registered?
_HANDWRITING_AVAILABLE = False
for _n, _b, _rf, _bf in _HANDWRITING_FONTS:
    try:
        pdfmetrics.getFont(_n)
        _HANDWRITING_AVAILABLE = True
        break
    except Exception:
        continue


import random as _hw_random


def _hw_font_pool(teacher):
    """Pool of registered handwriting fonts used to vary letter shapes.
    All five scanned styles are mixed so the same letter (e.g. 'a') does not
    always look identical, like real handwriting."""
    registered = []
    for _name, _bold, _rf, _bf in _HANDWRITING_FONTS:
        try:
            pdfmetrics.getFont(_name)
            registered.append(_name)
        except Exception:
            pass
    if not registered:
        registered = [_HANDWRITING_FONT]
    return registered


def _vary_plain_run(text, fs, rng, font_pool):
    """Vary a plain (tag-free) run of text character by character."""
    if not font_pool:
        font_pool = [_HANDWRITING_FONT]
    out = []
    run_font = rng.choice(font_pool)
    run_left = rng.randint(2, 5)
    for ch in text:
        if ch == ' ':
            out.append(' ')
            if rng.random() < 0.6:
                run_font = rng.choice(font_pool)
                run_left = rng.randint(2, 5)
            continue
        if ch == '\n':
            out.append('<br/>')
            continue
        if run_left <= 0:
            run_font = rng.choice(font_pool)
            run_left = rng.randint(2, 5)
        run_left -= 1
        delta = rng.choice((-1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5))
        size = max(8.0, min(16.0, float(fs) + delta))
        tag = f'<font name="{run_font}" size="{size:.1f}">{ch}</font>'
        r = rng.random()
        if r < 0.08:
            tag = f'<super>{tag}</super>'
        elif r < 0.16:
            tag = f'<sub>{tag}</sub>'
        out.append(tag)
    return ''.join(out)


def _hw_vary_text(text, style, rng, font_pool=None):
    """Vary font family and size per character (in short runs) to mimic
    natural handwriting where the same letter is never written identically.
    Run-length font selection keeps the style drifting naturally instead of
    switching font on every single glyph (ransom-note effect)."""
    if not isinstance(text, str):
        return text
    fs = getattr(style, 'fontSize', 11) or 11
    if not font_pool:
        font_pool = [_HANDWRITING_FONT]
    if '<' in text:
        parts = re.split(r'(<[^>]+>)', text)
        out_parts = []
        for part in parts:
            if part.startswith('<') and part.endswith('>'):
                out_parts.append(part)
                continue
            if not part:
                out_parts.append(part)
                continue
            out_parts.append(_vary_plain_run(part, fs, rng, font_pool))
        return ''.join(out_parts)
    return _vary_plain_run(text, fs, rng, font_pool)


def _hw_vary_elements(elements, teacher):
    """Apply per-character variation to paragraphs (incl. table cells)."""
    if not (teacher is not None):
        return
    rng = _hw_random.Random(_handwriting_seed(teacher))
    pool = _hw_font_pool(teacher)
    for el in list(elements):
        if isinstance(el, Paragraph):
            new_text = _hw_vary_text(el.text, el.style, rng, pool)
            if new_text != el.text:
                elements[elements.index(el)] = Paragraph(new_text, el.style)
        elif isinstance(el, Table):
            for row in getattr(el, '_cellvalues', []) or []:
                for i, cell in enumerate(row):
                    if isinstance(cell, Paragraph):
                        new_text = _hw_vary_text(cell.text, cell.style, rng, pool)
                        if new_text != cell.text:
                            row[i] = Paragraph(new_text, cell.style)


def _handwriting_seed(teacher):
    """Stable seed for a teacher's handwriting (id + phone + name)."""
    parts = '|'.join([
        str(getattr(teacher, 'id', '') or ''),
        str(getattr(teacher, 'phone_number', '') or ''),
        str(getattr(teacher, 'full_name', '') or ''),
    ])
    return sum(ord(c) for c in parts)


def _pick_handwriting_fonts(teacher):
    """Return (body_font, head_font) for handwritten mode, varying by teacher.
    The chosen style is saved on the teacher so regeneration reuses the same one."""
    registered = []
    for _name, _bold, _rf, _bf in _HANDWRITING_FONTS:
        try:
            pdfmetrics.getFont(_name)
            try:
                pdfmetrics.getFont(_bold)
                _head = _bold
            except Exception:
                _head = _name
            registered.append((_name, _head))
        except Exception:
            pass
    if not registered:
        return _HANDWRITING_FONT, _HANDWRITING_FONT_BOLD
    # Reuse saved style if valid
    saved = getattr(teacher, 'handwriting_style', '') or ''
    for _name, _head in registered:
        if saved == _name:
            return _name, _head
    # Pick a new style and save it
    seed = _handwriting_seed(teacher)
    idx = seed % len(registered)
    chosen_name, chosen_head = registered[idx]
    try:
        if teacher is not None and getattr(teacher, 'pk', None):
            teacher.handwriting_style = chosen_name
            teacher.save(update_fields=['handwriting_style'])
    except Exception:
        pass
    return chosen_name, chosen_head

import logging

# Optional PIL for watermark support
try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None


from .ai_utils import client, model_name, OPENROUTER_API_KEY, GROQ_API_KEY, GOOGLE_API_KEY, GenerateContentConfig
from .forms import SchemeOfWorkForm, LogbookForm

logger = logging.getLogger(__name__)

from field_app.models import (
    StudentTeacher, Subject, SchemeOfWork, LessonPlan,
    LogbookEntry, EducationLevel, ClassLevel, School,
    SchoolSubjectCapacity, StudentApplication, SchoolAssessment,
    AcademicYear, Textbook, BoardMember, BoardComment, Region, District,
)
from field_app.views.utils import (
    _cached_active_year, _cached_subjects, _cached_today_logbook,
    _invalidate_today_logbook, get_or_create_student_profile,
    get_current_academic_year, invalidate_student_cache,
)

from .models import (
    TLMTeacher, Testimonial, LessonNote, SubjectTopic, TopicSubtopic,
    TLMLogbookEntry, TLMTopicLogbook, GeneratedExam, PastPaper, MarkingScheme,
)


# =============================================================================
# PWA: Progressive Web App — manifest & service worker
# =============================================================================

def pwa_manifest(request):
    """Serve Web App Manifest for PWA install on mobile devices."""
    def _icon(size, purpose="any"):
        return {
            "src": static(f"curriculum/pwa/icon-{size}.png"),
            "sizes": f"{size}x{size}",
            "type": "image/png",
            "purpose": purpose,
        }

    manifest = {
        "name": "TLM Tanzania",
        "short_name": "TLM Tanzania",
        "description": "Teaching & Learning Materials",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#FFFFFF",  # Android launch screen = white
        "theme_color": "#FFFFFF",  # status bar / nav bar = white (no more green)
        "categories": ["education", "productivity", "books"],
        "lang": "sw",
        "dir": "ltr",
        "icons": [
            _icon(192),
            _icon(512),
            _icon(1024),
            _icon(512, "maskable"),
        ],
        "shortcuts": [
            {
                "name": "Scheme of Work",
                "short_name": "Scheme",
                "description": "Tengeneza Scheme of Work haraka",
                "url": "/curriculum/scheme/",
                "icons": [{"src": "/static/curriculum/pwa/icon-192.png", "sizes": "192x192"}]
            },
            {
                "name": "Lesson Plan",
                "short_name": "Lesson",
                "description": "Tengeneza Lesson Plan haraka",
                "url": "/curriculum/lesson-plan/",
                "icons": [{"src": "/static/curriculum/pwa/icon-192.png", "sizes": "192x192"}]
            },
            {
                "name": "Library",
                "short_name": "Library",
                "description": "Tazama mifano ya walimu wengine",
                "url": "/curriculum/library/",
                "icons": [{"src": "/static/curriculum/pwa/icon-192.png", "sizes": "192x192"}]
            },
            {
                "name": "Lesson Notes",
                "short_name": "Notes",
                "description": "Andika na hifadhi maelezo ya somo",
                "url": "/curriculum/lesson-notes/",
                "icons": [{"src": "/static/curriculum/pwa/icon-192.png", "sizes": "192x192"}]
            }
        ]
    }
    return JsonResponse(manifest)


def pwa_service_worker(request):
    """Serve the Service Worker JS for offline caching & PWA install."""
    sw_code = '''const CACHE_NAME = "tlm-v10-blue";
const STATIC_ASSETS = [
  "/static/curriculum/pwa/icon-192.png",
  "/static/curriculum/pwa/icon-512.png",
  "/static/curriculum/pwa/icon.svg",
  "/static/curriculum/tlm.css",
  "/static/curriculum/tlm-ui.js",
];

// ── Install: cache static assets ──
self.addEventListener("install", function(event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function(cache) {
      return cache.addAll(STATIC_ASSETS);
    })
  );
  self.skipWaiting();
});

// ── Activate: clean old caches ──
self.addEventListener("activate", function(event) {
  event.waitUntil(
    caches.keys().then(function(keys) {
      return Promise.all(
        keys.filter(function(k) { return k !== CACHE_NAME; })
            .map(function(k) { return caches.delete(k); })
      );
    })
  );
  self.clients.claim();
});

// ── Fetch: network-first, fallback to cache ──
self.addEventListener("fetch", function(event) {
  // Only handle GET requests
  if (event.request.method !== "GET") return;
  
  // Skip non-http(s) URLs
  if (!event.request.url.startsWith("http")) return;
  
  event.respondWith(
    fetch(event.request)
      .then(function(response) {
        // Cache successful responses
        if (response.status === 200) {
          const clone = response.clone();
          caches.open(CACHE_NAME).then(function(cache) {
            cache.put(event.request, clone);
          });
        }
        return response;
      })
      .catch(function() {
        // Offline: serve from cache
        return caches.match(event.request).then(function(cached) {
          return cached || new Response("Offline", { status: 503 });
        });
      })
  );
});
'''
    return HttpResponse(sw_code, content_type="application/javascript; charset=utf-8")


def _sanitize_json_control_chars(text):
    """Replace control characters inside JSON strings with their escaped forms.
    This handles AI responses that include literal newlines/tabs in string values,
    which would otherwise cause json.loads() to fail with 'Invalid control character'."""
    result = []
    in_str = False
    prev = ''
    for ch in text:
        if ch == '"' and prev != '\\':
            in_str = not in_str
        if in_str and ch in ('\n', '\r', '\t'):
            result.append({'\n': '\\n', '\r': '\\r', '\t': '\\t'}[ch])
        else:
            result.append(ch)
        prev = ch
    return ''.join(result)


# =============================================================================
# HELPER: Generate one batch of Scheme of Work data
# =============================================================================

def _generate_scheme_batch(prompt_text):
    """Make a single AI call for one batch of scheme data and parse the JSON response.
    Returns (scheme_data_list, response_text) or (None, response_text) on failure."""
    response = client.models.generate_content(model=model_name, contents=prompt_text)
    response_text = response.text
    logger.info(f"[Scheme Batch] AI response length: {len(response_text)} chars")

    # Strip markdown code blocks
    cleaned = re.sub(r'```(?:json)?\s*', '', response_text)
    cleaned = re.sub(r'```\s*', '', cleaned).strip()

    # Helper: parse first valid JSON array from text using bracket matching
    def _extract(text):
        start = text.find('[')
        if start == -1:
            return None
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == '\\' and in_str:
                esc = True
                continue
            if ch == '"' and not esc:
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == '[':
                depth += 1
            elif ch == ']':
                depth -= 1
                if depth == 0:
                    candidate = text[start:i+1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        try:
                            return json.loads(_sanitize_json_control_chars(candidate))
                        except json.JSONDecodeError:
                            continue
        # No closing bracket - extract complete objects
        candidate = text[start:]
        complete_objs = []
        i = 0
        obj_start = None
        obj_depth = 0
        in_str2 = False
        esc2 = False
        while i < len(candidate):
            ch = candidate[i]
            if esc2:
                esc2 = False
                i += 1
                continue
            if ch == '\\' and in_str2:
                esc2 = True
                i += 1
                continue
            if ch == '"' and not esc2:
                in_str2 = not in_str2
                i += 1
                continue
            if in_str2:
                i += 1
                continue
            if ch == '{':
                if obj_depth == 0:
                    obj_start = i
                obj_depth += 1
            elif ch == '}':
                obj_depth -= 1
                if obj_depth == 0 and obj_start is not None:
                    complete_objs.append(candidate[obj_start:i+1])
                    obj_start = None
            i += 1
        if complete_objs:
            rebuilt = '[' + ','.join(complete_objs) + ']'
            try:
                return json.loads(rebuilt)
            except json.JSONDecodeError:
                try:
                    return json.loads(_sanitize_json_control_chars(rebuilt))
                except json.JSONDecodeError:
                    pass
        # Bracket-closing fallback
        if candidate.count('"') % 2 == 1:
            candidate += '"'
        open_b = candidate.count('{')
        close_b = candidate.count('}')
        if open_b > close_b:
            candidate += '}' * (open_b - close_b)
        open_arr = candidate.count('[')
        close_arr = candidate.count(']')
        if open_arr > close_arr:
            candidate += ']' * (open_arr - close_arr)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            try:
                return json.loads(_sanitize_json_control_chars(candidate))
            except json.JSONDecodeError:
                return None

    scheme_data = _extract(cleaned)
    
    # Fallbacks
    if scheme_data is None:
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                for v in parsed.values():
                    if isinstance(v, list):
                        scheme_data = v
                        break
            elif isinstance(parsed, list):
                scheme_data = parsed
        except (json.JSONDecodeError, TypeError):
            try:
                parsed = json.loads(_sanitize_json_control_chars(cleaned))
                if isinstance(parsed, dict):
                    for v in parsed.values():
                        if isinstance(v, list):
                            scheme_data = v
                            break
                elif isinstance(parsed, list):
                        scheme_data = parsed
            except (json.JSONDecodeError, TypeError):
                pass

    if scheme_data is None:
        for attempt in [cleaned, _sanitize_json_control_chars(cleaned)]:
            try:
                m = re.search(r'\[.*?\]', attempt, re.DOTALL)
                candidate = m.group() if m else None
                if not candidate:
                    start = attempt.find('[')
                    if start != -1:
                        candidate = attempt[start:]
                if candidate:
                    open_b = candidate.count('{')
                    close_b = candidate.count('}')
                    if open_b > close_b:
                        candidate += '}' * (open_b - close_b)
                    open_arr = candidate.count('[')
                    close_arr = candidate.count(']')
                    if open_arr > close_arr:
                        candidate += ']' * (open_arr - close_arr)
                    try:
                        scheme_data = json.loads(candidate)
                    except json.JSONDecodeError:
                        try:
                            scheme_data = json.loads(_sanitize_json_control_chars(candidate))
                        except json.JSONDecodeError:
                            continue
                    if scheme_data:
                        break
            except (json.JSONDecodeError, TypeError):
                continue

    # Post-process: convert arrays to strings
    if scheme_data and isinstance(scheme_data, list):
        for row in scheme_data:
            for key in row:
                if isinstance(row[key], list):
                    row[key] = ', '.join(str(v) for v in row[key] if v)
                elif not isinstance(row[key], str):
                    row[key] = str(row[key] or '')

    return scheme_data, response_text


# =============================================================================
# HELPER: Check/Get TLM teacher from session
# =============================================================================

def get_tlm_teacher(request):
    """Get the registered TLM teacher from session, or None."""
    teacher_id = request.session.get('tlm_teacher_id')
    if teacher_id:
        try:
            return TLMTeacher.objects.get(id=teacher_id)
        except TLMTeacher.DoesNotExist:
            del request.session['tlm_teacher_id']
    return None


# =============================================================================
# CACHED HELPERS — reduce DB load on hot pages
# =============================================================================

# TTLs (seconds)
_CACHE_LANDING = 60       # landing stats — 1 min
_CACHE_STATIC = 600        # subjects/levels/classes — 10 min
_CACHE_SYLLABUS = 3600     # topics/subtopics — 1 hour
_CACHE_LOGBOOK_COUNTS = 120  # logbook PDF counts — 2 min


def _cached_landing_stats():
    """Cached landing-page statistics + testimonials (single cache get instead of
    6 DB queries on every page load)."""
    stats = cache.get('curriculum_landing_stats')
    if stats is not None:
        return stats
    from django.db.models import Count
    stats = {
        'total_teachers': TLMTeacher.objects.count(),
        'total_schemes': SchemeOfWork.objects.count(),
        'total_lesson_plans': LessonPlan.objects.count(),
        'total_logbooks': LogbookEntry.objects.count(),
        'total_notes': LessonNote.objects.count(),
        'testimonials': list(Testimonial.objects.filter(is_approved=True)
                             .select_related('teacher__school')[:6]),
    }
    cache.set('curriculum_landing_stats', stats, _CACHE_LANDING)
    return stats


def _cached_subjects_by_level():
    """Cached {level_key: [{'id','name'}, ...]} for all 4 education levels.
    Used by registration, scheme, lesson-plan and notes-library pages."""
    data = cache.get('curriculum_subjects_by_level')
    if data is not None:
        return data
    data = {
        'primary': list(Subject.objects.filter(level='primary').order_by('name').values('id', 'name')),
        'secondary': list(Subject.objects.filter(level='secondary').order_by('name').values('id', 'name')),
        'advanced': list(Subject.objects.filter(level='advanced').order_by('name').values('id', 'name')),
        'technical': list(Subject.objects.filter(level='technical').order_by('name').values('id', 'name')),
    }
    cache.set('curriculum_subjects_by_level', data, _CACHE_STATIC)
    return data


def _subjects_for_level(level_name):
    """Map an EducationLevel name → its subject list (uses cached data)."""
    subs = _cached_subjects_by_level()
    ln = (level_name or '').lower()
    if 'primary' in ln:
        return subs['primary']
    if 'advanced' in ln:
        return subs['advanced']
    if 'technical' in ln or 'veta' in ln:
        return subs['technical']
    return subs['secondary']


def _cached_level_classes():
    """Cached {level_id: [{'id','name'}], ...} — classes grouped by education level."""
    data = cache.get('curriculum_level_classes')
    if data is not None:
        return data
    classes_by_level = {}
    for cl in ClassLevel.objects.select_related('education_level').order_by('education_level', 'order'):
        classes_by_level.setdefault(cl.education_level_id, []).append({'id': cl.id, 'name': cl.name})
    cache.set('curriculum_level_classes', classes_by_level, _CACHE_STATIC)
    return classes_by_level


def _cached_education_levels():
    """Cached list of EducationLevel objects (ordered)."""
    levels = cache.get('curriculum_education_levels')
    if levels is not None:
        return levels
    levels = list(EducationLevel.objects.all().order_by('order'))
    cache.set('curriculum_education_levels', levels, _CACHE_STATIC)
    return levels


def _cached_topic_subtopics(topic_id):
    """Cached subtopics for a topic (syllabus data — rarely changes)."""
    try:
        topic_id = int(topic_id)
    except (TypeError, ValueError):
        return []
    key = f'curriculum_subtopics_{topic_id}'
    data = cache.get(key)
    if data is not None:
        return data
    data = list(TopicSubtopic.objects.filter(topic_id=topic_id).order_by('order').values('id', 'name'))
    cache.set(key, data, _CACHE_SYLLABUS)
    return data


# =============================================================================
# LANDING PAGE (public) — cached statistics
# =============================================================================

@never_cache
def landing(request):
    """Public landing page — shows tools. If teacher is registered, greet them."""
    teacher = get_tlm_teacher(request)

    # Cached DB statistics + testimonials (10-min TTL)
    stats = _cached_landing_stats()

    return render(request, 'curriculum/landing.html', {
        'teacher': teacher,
        'total_teachers': stats['total_teachers'],
        'total_schemes': stats['total_schemes'],
        'total_lesson_plans': stats['total_lesson_plans'],
        'total_logbooks': stats['total_logbooks'],
        'total_notes': stats['total_notes'],
        'testimonials': stats['testimonials'],
    })


def about_view(request):
    """Kuhusu Sisi page (new UI)."""
    about_blocks = [
        ('alert-triangle', 'Changamoto',
         'Mwalimu hutumia saa nyingi kuandaa Scheme of Work, Lesson Plan na Logbook kwa mkono. '
         'Kila muhula anatakiwa kufuata muundo ule ule wa TIE, jambo linalopunguza muda wa kufundisha.'),
        ('lightbulb', 'Suluhisho Letu',
         'TLM Tanzania inamsaidia mwalimu kutengeneza nyaraka hizo kwa muundo rasmi kwa dakika chache, '
         'kisha kuzihifadhi na kuzipakua kama PDF tayari kuchapishwa.'),
        ('target', 'Lengo Letu',
         'Kila mwalimu Tanzania apate nyenzo bora za kufundishia bila gharama, kwa kutumia simu yake.'),
    ]

    team = [
        dict(initials='HH', name='Hajj Hussein Hamisi', role='SYSTEM ADMIN',
             bio='Anasimamia mfumo mzima wa TLM Tanzania: seva, usalama wa taarifa za walimu na '
                 'uendeshaji wa kila siku wa mfumo.',
             degree='Shahada ya Kwanza ya Sayansi ya Uhandisi wa Programu',
             phone='+255625607088', phone_display='+255 625 607 088'),
        dict(initials='HS', name='Hamisi Selemani Hamisi', role='AFISA MTENDAJI MKUU',
             bio='Anaongoza utekelezaji, uratibu na mwelekeo wa kila siku wa TLM Tanzania, pamoja na '
                 'mawasiliano na walimu.',
             degree='Shahada ya Kwanza ya Sayansi ya Uhandisi wa Programu',
             phone='+255763795801', phone_display='+255 763 795 801'),
    ]

    return render(request, 'curriculum/about.html', {
        'tlm_teacher': get_tlm_teacher(request),
        'about_blocks': about_blocks,
        'team': team,
        'contact_email': 'huseinhaj09@gmail.com',
    })


def login_view(request):
    """Ingia kwa namba ya simu tu (hakuna password)."""
    if get_tlm_teacher(request):
        return redirect('curriculum:landing')

    form = {}
    if request.method == 'POST':
        phone = (request.POST.get('phone') or '').strip()
        digits = re.sub(r'\D', '', phone)
        teacher = TLMTeacher.objects.filter(phone_number=phone).first() if phone else None
        if teacher is None and len(digits) >= 9:
            teacher = TLMTeacher.objects.filter(phone_number__endswith=digits[-9:]).first()
        if teacher:
            request.session['tlm_teacher_id'] = teacher.id
            first = teacher.full_name.split()[0].title() if teacher.full_name else ''
            if first:
                messages.success(request, f'Karibu tena, {first}! Umeingia kwenye akaunti yako.')
            else:
                messages.success(request, 'Karibu tena! Umeingia kwenye akaunti yako.')
            return redirect('curriculum:landing')
        form = {'errors': True}

    return render(request, 'curriculum/login.html', {'form': form, 'tlm_teacher': None})


# =============================================================================
# TEMPLATE LIBRARY — browse saved schemes & lesson plans
# =============================================================================

@never_cache
def template_library(request):
    """Browse ALL saved schemes and lesson plans from all teachers.
    Paginated (25/page) + cached totals to keep the page fast as the library grows."""
    teacher = get_tlm_teacher(request)
    
    # Show ALL schemes and lesson plans from ALL teachers — not just the logged-in user
    # This creates a shared library where everyone can see what others have created
    try:
        page = max(1, int(request.GET.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    per_page = 25
    offset = (page - 1) * per_page

    # Cached counts for stats (10 min)
    totals = cache.get('curriculum_library_totals')
    if totals is None:
        totals = {
            'schemes': SchemeOfWork.objects.count(),
            'lessons': LessonPlan.objects.count(),
        }
        cache.set('curriculum_library_totals', totals, _CACHE_LANDING)

    all_schemes = list(SchemeOfWork.objects.all().select_related(
        'subject', 'school'
    ).order_by('-updated_at')[offset:offset + per_page])
    
    all_lessons = list(LessonPlan.objects.all().select_related(
        'subject'
    ).order_by('-created_at')[offset:offset + per_page])

    # Clamp: if a deep page has no items but earlier pages do, go back to page 1
    if page > 1 and not all_schemes and not all_lessons:
        return redirect(f"{reverse('curriculum:template_library')}?page=1")
    
    has_more = offset + per_page < max(totals['schemes'], totals['lessons'])
    
    return render(request, 'curriculum/library.html', {
        'teacher': teacher,
        'schemes': all_schemes,
        'lesson_plans': all_lessons,
        'total_schemes_count': totals['schemes'],
        'total_lessons_count': totals['lessons'],
        'page': page,
        'has_prev': page > 1,
        'has_next': has_more,
        'next_page': page + 1,
        'prev_page': page - 1,
    })


# =============================================================================
# TLM LOGOUT — clear session for TLM teachers
# =============================================================================

def tlm_logout(request):
    """Logout from TLM system — clears the TLM teacher session and Django auth."""
    # Clear the TLM teacher session
    if 'tlm_teacher_id' in request.session:
        del request.session['tlm_teacher_id']
    # Also clear Django auth session (in case user is both TLM + Django logged in)
    django_logout(request)
    return redirect('curriculum:landing')


# =============================================================================
# SUBMIT TESTIMONIAL / FEEDBACK
# =============================================================================

@require_POST
def ajax_submit_testimonial(request):
    """Submit a testimonial/feedback from a teacher."""
    try:
        data = json.loads(request.body)
        message = data.get('message', '').strip()
        teacher_name = data.get('teacher_name', '').strip()
        school_name = data.get('school_name', '').strip()
        
        if not message or not teacher_name:
            return JsonResponse({'success': False, 'error': 'Tafadhali jaza jina na ujumbe.'}, status=400)
        
        teacher = get_tlm_teacher(request)
        
        testimonial = Testimonial.objects.create(
            teacher=teacher,
            teacher_name=teacher_name,
            school_name=school_name,
            message=message,
            is_approved=True,  # Auto-approve for now
        )
        # Landing page shows cached testimonials — refresh it
        cache.delete('curriculum_landing_stats')
        
        return JsonResponse({'success': True, 'id': testimonial.id})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


# =============================================================================
# TEACHER REGISTRATION (simple — no login needed)
# =============================================================================

def teacher_register(request):
    """
    Registration page: teacher selects Region → District → School → 
    (auto Education Level) → Class → Stream → Subject → Registered Students.
    If already registered (session), redirect to landing.
    """
    # Check if already registered
    teacher = get_tlm_teacher(request)
    if teacher and request.method == 'GET':
        # Already registered — redirect where they were going
        next_url = request.GET.get('next', 'curriculum:landing')
        return redirect(next_url)

    regions = Region.objects.all().order_by('name')
    subjects = Subject.objects.all().order_by('name')
    
    import json as _json
    education_levels = _cached_education_levels()
    classes_by_level = _cached_level_classes()

    # Masomo kwa kila ngazi ya elimu (Primary→primary, Technical/VETA→technical, n.k.)
    subjects_by_level = {
        lvl.id: _subjects_for_level(lvl.name)
        for lvl in education_levels
    }

    context = {
        'regions': regions,
        'subjects': subjects,
        'education_levels': education_levels,
        'classes_by_level_json': _json.dumps(classes_by_level),
        'subjects_by_level_json': _json.dumps(subjects_by_level),
    }

    # The new 5-step wizard submits ONE form at the end (Hati 1 §3):
    # full_name, phone, level, region_id, district_id, school_id (or
    # school_name when typed), class_name, stream, subject, boys, girls.
    if request.method != 'POST':
        if request.GET.get('next'):
            request.session['tlm_next'] = request.GET['next']
        return render(request, 'curriculum/teacher_register.html', context)

    p = request.POST
    full_name = (p.get('full_name') or '').strip()
    phone = (p.get('phone') or '').strip()
    digits = re.sub(r'\D', '', phone)

    if len(full_name) < 3 or len(digits) < 9:
        messages.error(request, 'Jaza jina kamili na namba sahihi ya simu.')
        return render(request, 'curriculum/teacher_register.html', context)

    existing = TLMTeacher.objects.filter(phone_number=phone).first()
    if existing is None:
        existing = TLMTeacher.objects.filter(phone_number__endswith=digits[-9:]).first()
    if existing:
        messages.error(request, 'Namba hii imetumika. Ingia badala yake.')
        return render(request, 'curriculum/teacher_register.html', context)

    region = Region.objects.filter(pk=p.get('region_id')).first() if p.get('region_id') else None
    district = District.objects.filter(pk=p.get('district_id')).first() if p.get('district_id') else None
    school = School.objects.filter(pk=p.get('school_id')).first() if p.get('school_id') else None

    # A school typed by hand is accepted (contract: school_id OR school_name).
    typed_school = (p.get('school_name') or '').strip()
    if school is None and typed_school and district is not None:
        school = School.objects.filter(name__iexact=typed_school, district=district).first()
        if school is None:
            school = School.objects.create(
                name=typed_school,
                district=district,
                level={'primary': 'Primary', 'alevel': 'Secondary'}.get(
                    p.get('level'), 'Secondary'),
            )
    if school is None:
        messages.error(request, 'Chagua shule yako (au andika jina la shule).')
        return render(request, 'curriculum/teacher_register.html', context)

    subject = Subject.objects.filter(
        name__iexact=(p.get('subject') or '').strip()).first()

    def _num(value):
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            return 0

    try:
        teacher = TLMTeacher.objects.create(
            full_name=full_name,
            phone_number=phone,
            region=region,
            district=district,
            school=school,
            class_name=(p.get('class_name') or '').strip(),
            stream=(p.get('stream') or '').strip(),
            subject=subject,
            total_boys=_num(p.get('boys')),
            total_girls=_num(p.get('girls')),
        )
    except IntegrityError:
        messages.error(request, 'Namba hii imetumika. Ingia badala yake.')
        return render(request, 'curriculum/teacher_register.html', context)

    request.session['tlm_teacher_id'] = teacher.id
    cache.delete('curriculum_landing_stats')

    next_url = request.session.pop('tlm_next', '') or ''
    if next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect('curriculum:dashboard')


def ajax_get_districts(request):
    """AJAX: Get districts for a given region."""
    region_id = request.GET.get('region_id')
    if not region_id:
        return JsonResponse([], safe=False)
    districts = District.objects.filter(region_id=region_id).order_by('name')
    return JsonResponse([{'id': d.id, 'name': d.name} for d in districts], safe=False)


def ajax_get_schools(request):
    """AJAX: Get schools for a given district."""
    district_id = request.GET.get('district_id')
    if not district_id:
        return JsonResponse([], safe=False)
    schools = School.objects.filter(district_id=district_id).order_by('name')
    return JsonResponse([{'id': s.id, 'name': s.name, 'level': s.level} for s in schools], safe=False)


def ajax_save_teacher(request):
    """AJAX: Save teacher registration."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)
    
    data = json.loads(request.body)
    
    full_name = data.get('full_name', '').strip()
    phone_number = data.get('phone_number', '').strip()
    region_id = data.get('region_id')
    district_id = data.get('district_id')
    school_id = data.get('school_id')
    class_name = data.get('class_name', '').strip()
    stream = data.get('stream', '').strip()
    subject_id = data.get('subject_id')
    total_boys = data.get('total_boys', 0)
    total_girls = data.get('total_girls', 0)
    
    if not all([full_name, phone_number, region_id, district_id, school_id, subject_id]):
        return JsonResponse({'success': False, 'error': 'Tafadhali jaza sehemu zote.'}, status=400)
    
    # ENFORCE unique phone number: reject if already registered to another user
    existing = TLMTeacher.objects.filter(phone_number=phone_number).first()
    if existing:
        return JsonResponse({
            'success': False,
            'error': 'Namba hii ya simu tayari imesajiliwa kwa mwalimu mwingine. Tafadhali tumia sehemu ya "Tayari umesajiliwa?" juu ya ukurasa au wasiliana na msimamizi.',
            'phone_exists': True,
        }, status=409)
    
    # Wrap in try-except for security: prevent duplicate phone numbers (race condition)
    try:
        teacher = TLMTeacher.objects.create(
            full_name=full_name,
            phone_number=phone_number,
            region_id=region_id,
            district_id=district_id,
            school_id=school_id,
            class_name=class_name,
            stream=stream,
            subject_id=subject_id,
            total_boys=int(total_boys) if total_boys else 0,
            total_girls=int(total_girls) if total_girls else 0,
        )
        request.session['tlm_teacher_id'] = teacher.id
        # Landing page shows cached teacher count — refresh it
        cache.delete('curriculum_landing_stats')
        return JsonResponse({'success': True, 'is_new': True})
    except IntegrityError:
        # Race condition: another request got there first
        return JsonResponse({
            'success': False,
            'error': 'Namba hii ya simu tayari imesajiliwa. Tafadhali tumia sehemu ya utafutaji juu ya ukurasa.',
            'phone_exists': True,
        }, status=409)


def ajax_lookup_teacher(request):
    """AJAX: Lookup returning teacher by phone number. Accepts ?remember=1 for 30-day session."""
    phone = request.GET.get('phone', '').strip()
    remember = request.GET.get('remember', '0') == '1'
    if not phone:
        return JsonResponse({'found': False})
    
    teacher = TLMTeacher.objects.filter(phone_number=phone).first()
    if teacher:
        request.session['tlm_teacher_id'] = teacher.id
        # Set session to expire in 30 days if remember me is checked
        if remember:
            request.session.set_expiry(60 * 60 * 24 * 30)  # 30 days
        else:
            request.session.set_expiry(0)  # Browser session
        return JsonResponse({
            'found': True,
            'full_name': teacher.full_name,
            'school_name': teacher.school.name if teacher.school else '',
        })
    return JsonResponse({'found': False})


# =============================================================================
# DASHBOARD (login required)
# =============================================================================

@curriculum_login_required
def dashboard(request):
    """Standalone curriculum dashboard — overview of schemes, lesson plans & logbooks."""
    try:
        student = StudentTeacher.objects.select_related('selected_school').get(user=request.user)
    except StudentTeacher.DoesNotExist:
        # FIX: was redirecting to itself (infinite loop). Send user to profile creation.
        messages.error(request, "Tafadhali jaza wasifu wako kwanza.")
        return redirect(reverse('profile_create'))

    school = student.selected_school
    today = timezone.now().date()

    # Stats
    schemes_count = SchemeOfWork.objects.filter(student=student).count()
    lesson_plans_count = LessonPlan.objects.filter(student=student).count()
    logbook_today = LogbookEntry.objects.filter(student=student, date=today).first()
    logbook_count = LogbookEntry.objects.filter(student=student).count()
    this_month_logbooks = LogbookEntry.objects.filter(
        student=student, date__year=today.year, date__month=today.month
    ).count()
    # Lesson Notes — scoped to the student's school (LessonNote links to TLM teachers at a school)
    notes_count = LessonNote.objects.filter(school=school).count() if school else 0

    # Recent items
    recent_schemes = SchemeOfWork.objects.filter(student=student).select_related('subject').order_by('-updated_at')[:3]
    recent_lessons = LessonPlan.objects.filter(student=student).select_related('subject').order_by('-created_at')[:3]
    recent_logbooks = LogbookEntry.objects.filter(student=student).select_related('subject_taught').order_by('-date')[:5]

    return render(request, 'curriculum/dashboard.html', {
        'student': student,
        'school': school,
        'schemes_count': schemes_count,
        'lesson_plans_count': lesson_plans_count,
        'logbook_today': logbook_today,
        'logbook_count': logbook_count,
        'this_month_logbooks': this_month_logbooks,
        'notes_count': notes_count,
        'recent_schemes': recent_schemes,
        'recent_lessons': recent_lessons,
        'recent_logbooks': recent_logbooks,
        'today': today,
    })


# =============================================================================
# AZIMIO LA KAZI (KISWAHILI) — Column name mappings & helpers
# =============================================================================

# English → Swahili column names for Scheme of Work / Azimio la Kazi
SWAHILI_SCHEME_KEYS = {
    'Main Competence': 'UMAHIRI MKUU',
    'Specific Competences': 'UMAHIRI MAHUSUSI',
    'Main Learning Activities': 'SHUGHULI KUU ZA UJIFUNZAJI',
    'Specific Learning Activities': 'SHUGHULI NDOGO ZA UJIFUNZAJI',
    'Month': 'MWEZI',
    'Week': 'WIKI',
    'Number of Periods': 'VIPINDI',
    'Teaching and Learning Methods': 'MBINU ZA UJIFUNZAJI NA UFUNDISHAJI',
    'Teaching and Learning Resources': 'ZANA ZA UJIFUNZAJI NA UFUNDISHAJI',
    'Assessment Tools': 'ZANA ZA UPIMAJI',
    'References': 'REJEA',
    'Remarks': 'MAONI',
}

# Reverse map: Swahili → English
ENGLISH_SCHEME_KEYS = {v: k for k, v in SWAHILI_SCHEME_KEYS.items()}

# English → Swahili month names
SWAHILI_MONTHS = {
    'JANUARY': 'JANUARI', 'FEBRUARY': 'FEBRUARI', 'MARCH': 'MACHI',
    'APRIL': 'APRILI', 'MAY': 'MEI', 'JUNE': 'JUNI',
    'JULY': 'JULAI', 'AUGUST': 'AGOSTI', 'SEPTEMBER': 'SEPTEMBA',
    'OCTOBER': 'OKTOBA', 'NOVEMBER': 'NOVEMBA', 'DECEMBER': 'DESEMBA',
}

# =============================================================================
# SWAHILI PDF LABELS — English → Kiswahili translations for ALL PDF headers
# =============================================================================

# Comprehensive translation dictionary for ALL PDF labels
SWAHILI_ALL_LABELS = {
    # Ministry headers
    "PRIME MINISTER'S OFFICE": "OFISI YA WAZIRI MKUU",
    "REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT": "TAWALA ZA MIKOA NA SERIKALI ZA MITAA",
    "TEACHER'S LESSON PLAN": "MPANGO WA SOMO LA MWALIMU",
    "SCHEME OF WORK": "AZIMIO LA KAZI",
    # Info table labels (SOW & LP)
    "Teacher's Name": 'Jina la Mwalimu',
    'School Name': 'Jina la Shule',
    'Subject': 'Somo',
    'Class': 'Darasa',
    'Term': 'Muhula',
    'Year': 'Mwaka',
    'Total Weeks': 'Jumla ya Wiki',
    'Syllabus': 'Silabasi',
    'Duration': 'Muda',
    'Topic': 'Mada',
    'Subtopic': 'Mada Ndogo',
    'Date': 'Tarehe',
    'Students': 'Wanafunzi',
    'Teacher': 'Mwalimu',
    'Term/Year': 'Muhula/Mwaka',
    # Lesson Development
    'Main Competence': 'Umahiri Mkuu',
    'Specific Competence': 'Umahiri Mahususi',
    'Main Activity': 'Shughuli Kuu',
    'Specific Activity': 'Shughuli Mahususi',
    'Teaching & Learning Resources': 'Zana za Ufundishaji na Ujifunzaji',
    'References': 'Marejeo',
    'Lesson Development (IDDR Model)': 'Ukuzaji wa Somo (Muundo wa IDDR)',
    # IDDR Table headers
    'Stage': 'Hatua',
    'Time': 'Muda',
    'Teaching Activities': 'Shughuli za Ufundishaji',
    'Learning Activities': 'Shughuli za Ujifunzaji',
    'Assessment Criteria': 'Vigezo vya Upimaji',
    'Remarks': 'Maoni',
    # Student statistics
    'Registered': 'Waliojiandikisha',
    'Present': 'Waliohudhuria',
    'Absent': 'Wasiohudhuria',
    'Boys': 'Wavulana',
    'Girls': 'Wasichana',
    'Total': 'Jumla',
    # Remarks sub-labels
    '1. Strength': '1. Nguvu',
    '2. Weakness': '2. Udhaifu',
    '3. Way Forward': '3. Hatua Zifuatazo',
}


def _tl(label, mode):
    """Get translated label. If mode is Swahili (truthy), return Kiswahili translation."""
    if mode:
        return SWAHILI_ALL_LABELS.get(label, label)
    return label


def _has_swahili_keys(rows):
    """Check if scheme data uses Swahili column keys."""
    if not rows:
        return False
    first = rows[0] if isinstance(rows, list) else rows
    if not isinstance(first, dict):
        return False
    sw_keys = set(SWAHILI_SCHEME_KEYS.values())
    return bool(sw_keys & set(first.keys()))


def _normalize_scheme_keys(rows):
    """Convert Swahili keys to English keys for internal processing."""
    if not rows or not _has_swahili_keys(rows):
        return rows
    result = []
    for row in rows:
        new_row = {}
        for k, v in row.items():
            en_k = ENGLISH_SCHEME_KEYS.get(k, k)
            new_row[en_k] = v
        result.append(new_row)
    return result


def _to_swahili_keys(rows):
    """Convert English keys to Swahili keys for Azimio la Kazi output."""
    if not rows:
        return rows
    result = []
    for row in rows:
        new_row = {}
        for k, v in row.items():
            sw_k = SWAHILI_SCHEME_KEYS.get(k, k)
            sw_v = v
            # Convert month values to Swahili too
            if k in ('Month', 'MWEZI') and v:
                mth_upper = v.strip().upper()
                sw_v = SWAHILI_MONTHS.get(mth_upper, v)
            # Convert week format: keep as numbers for Kiswahili
            elif k in ('Week', 'WIKI') and v:
                week_str = str(v).strip()
                # Remove 'st', 'nd', 'rd', 'th' suffixes for Kiswahili format
                week_str = re.sub(r'(\d+)(st|nd|rd|th)', r'\1', week_str)
                sw_v = week_str
            else:
                sw_v = v
            new_row[sw_k] = sw_v
        result.append(new_row)
    return result


def _is_kiswahili_mode(language_param, subject, school_level):
    """
    Return True if the output should be in Kiswahili (Azimio la Kazi format).
    # NOTE: Keep sync'ed with _get_language_instruction() — same detection logic.
    
    Rules:
    - If user explicitly chose 'english' → False (English)
    - If user explicitly chose 'kiswahili' → True (Kiswahili)
    - Otherwise (auto) → auto-detect based on subject & school level
    """
    if language_param == 'kiswahili':
        return True
    if language_param == 'english':
        return False
    subj_lower = subject.lower()
    lvl_lower = (school_level or '').lower()
    if 'primary' in lvl_lower:
        if subj_lower in ('english', 'english language'):
            return False
        return True
    if 'secondary' in lvl_lower or 'ordinary' in lvl_lower or 'advanced' in lvl_lower:
        if subj_lower in ('kiswahili', 'swahili'):
            return True
        return False
    return False


# =============================================================================
# HELPER: Expand compact AI rows into a bigger document
# =============================================================================

def _expand_scheme_rows(rows, target_multiplier=3, advanced=False):
    """
    Take compact AI rows and expand them by splitting multi-week rows
    into individual week rows. This creates a bigger document without
    requiring the AI to generate more tokens.
    
    Example: "Week: 1st-4th" becomes 4 rows: "1st", "2nd", "3rd", "4th"
    Each expanded row keeps all other fields from the original.
    Handles both English and Swahili (Azimio la Kazi) column keys.
    
    advanced=True → A-Level mwaka huanza Julai (mwezi 7) hadi Juni mwakani (6),
    hivyo month sorting inaanza JULY si JANUARY.
    """
    import re as _re
    
    # Normalize Swahili keys to English for internal processing
    was_swahili = _has_swahili_keys(rows)
    if was_swahili:
        rows = _normalize_scheme_keys(rows)
        # Swahili months -> English months for month_order sorting
        reverse_sw_months = {v: k for k, v in SWAHILI_MONTHS.items()}
        for row in rows:
            mth = (row.get('Month') or '').strip().upper()
            if mth in reverse_sw_months:
                row['Month'] = reverse_sw_months[mth]
    
    expanded = []
    
    for row in rows:
        week = (row.get('Week') or '').strip()
        
        # Try to split week ranges like "1st-4th", "1st & 2nd", "1st - 4th"
        weeks = _parse_week_range(week) if week else None
        
        if weeks and len(weeks) > 1:
            # Split into individual weeks, adjust periods proportionally
            total_periods = _parse_periods(row.get('Number of Periods', ''))
            periods_per = max(1, total_periods // len(weeks)) if total_periods > 0 else 0
            
            for w in weeks:
                new_row = dict(row)
                new_row['Week'] = w
                if periods_per > 0:
                    new_row['Number of Periods'] = str(periods_per)
                expanded.append(new_row)
        else:
            expanded.append(row)
    
    # NOTE: hapa zamani kulikuwa na uongezaji wa mistari ya nakala ("1st & 2nd")
    # ili kuongeza ukubwa wa waraka. Ulikuwa unaingiza wiki zinazorudiwa
    # (wiki moja ikionekana mara mbili) kwenye Scheme of Work, hivyo umeondolewa.
    
    # Sort by month order for proper presentation
    # Advanced (A-Level): mwaka wa masomo Julai → Juni mwakani, hivyo JULY=1
    if advanced:
        month_order = {
            'JULY': 1, 'AUGUST': 2, 'SEPTEMBER': 3, 'OCTOBER': 4,
            'NOVEMBER': 5, 'DECEMBER': 6, 'JANUARY': 7, 'FEBRUARY': 8,
            'MARCH': 9, 'APRIL': 10, 'MAY': 11, 'JUNE': 12
        }
    else:
        month_order = {
            'JANUARY': 1, 'FEBRUARY': 2, 'MARCH': 3, 'APRIL': 4,
            'MAY': 5, 'JUNE': 6, 'JULY': 7, 'AUGUST': 8,
            'SEPTEMBER': 9, 'OCTOBER': 10, 'NOVEMBER': 11, 'DECEMBER': 12
        }
    expanded.sort(key=lambda r: (
        month_order.get((r.get('Month') or '').strip().upper(), 99),
        r.get('Week', '')
    ))
    
    return expanded


def _parse_week_range(week_str):
    """Parse week string like '1st-4th', '1st & 2nd', '1st,2nd,3rd' into list.
    Handles ranges (1st-4th → all 4 weeks) and comma/ampersand lists."""
    import re as _re
    original = week_str.strip()
    # Detect range: Nst-Mth or Nst - Mth
    range_m = _re.match(r'(\d+)(?:st|nd|rd|th)\s*[-–]\s*(\d+)(?:st|nd|rd|th)', original, _re.IGNORECASE)
    if range_m:
        start = int(range_m.group(1))
        end = int(range_m.group(2))
        if 1 <= start <= end <= 52:
            result = []
            for num in range(start, end + 1):
                suffix = 'st' if num == 1 else 'nd' if num == 2 else 'rd' if num == 3 else 'th'
                result.append(f"{num}{suffix}")
            return result
    # Fallback: comma/ampersand separated list
    cleaned = original.lower()
    cleaned = cleaned.replace('&', ',').replace('-', ',').replace('to', ',')
    cleaned = _re.sub(r'\s+', '', cleaned)
    parts = cleaned.split(',')
    result = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        m = _re.match(r'(\d+)(?:st|nd|rd|th)?', p)
        if m:
            num = int(m.group(1))
            if 1 <= num <= 52:
                suffix = 'st' if num == 1 else 'nd' if num == 2 else 'rd' if num == 3 else 'th'
                result.append(f"{num}{suffix}")
    return result if len(result) > 1 else None


def _parse_periods(period_str):
    """Parse period string like '6' or '3-6' into total number."""
    import re as _re
    if not period_str:
        return 0
    m = _re.match(r'(\d+)', str(period_str).strip())
    if m:
        return int(m.group(1))
    return 0


# =============================================================================
# LANGUAGE HELPER — Used by both Scheme & Lesson Plan generation
# =============================================================================

def _get_language_instruction(language_param, subject, school_level):
    """
    STRONG language instruction for Scheme of Work generation.
    Lists EVERY field explicitly so the AI follows it 100%.
    """
    subject_lower = subject.lower()
    school_level_lower = (school_level or '').lower()

    # ── ENGLISH: force everything to English ──
    if language_param == 'english':
        return (
("\n"
            "============================================\n"
            "⚠️  LANGUAGE RULE — ALL FIELDS IN ENGLISH ⚠️\n"
            "============================================\n"
            "EVERY field value below MUST be in ENGLISH ONLY:\n"
            "  - Main Competence → ENGLISH | Specific Competences → ENGLISH\n"
            "  - Main Learning Activities → ENGLISH | Specific Learning Activities → ENGLISH\n"
            "  - Month → ENGLISH (JANUARY, FEBRUARY etc)\n"
            "  - Week → ENGLISH (1st, 2nd, 3rd...) | Periods → numbers\n"
            "  - Methods, Resources, Assessment, References, Remarks → ALL ENGLISH\n"
            "FAIL: If any value is Swahili, the output is WRONG.\n"
            "============================================\n")
        )

    # ── KISWAHILI: AZIMIO LA KAZI format - ULTRA-STRONG ----
    elif language_param == 'kiswahili':
        return (
"\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"⚠️  KANUNI KAKAWA YA LUGHA - LAZIMA UFUATE KAMILI KAMILI ⚠️\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Unazalisha AZIMIO LA KAZI kwa KISWAHILI - KILA KITU (column names na values) LAZIMA kiwe KISWAHILI TU:\n" +
"\n" +
"COLUMN NAMES za JSON LAZIMA ziwe hizi kwa KISWAHILI (sio Kiingereza):\n" +
"  UMAHIRI MKUU      (sio 'Main Competence')\n" +
"  UMAHIRI MAHUSUSI   (sio 'Specific Competences')\n" +
"  SHUGHULI KUU ZA UJIFUNZAJI  (sio 'Main Learning Activities')\n" +
"  SHUGHULI NDOGO ZA UJIFUNZAJI  (sio 'Specific Learning Activities')\n" +
"  MWEZI              (sio 'Month' - tumia JANUARI, FEBRUARI, MACHI, APRILI, MEI, JUNI, JULAI, AGOSTI, SEPTEMBA, OKTOBA, NOVEMBA, DESEMBA)\n" +
"  WIKI               (sio 'Week' - tumia namba tu: 1, 2, 3, 4... au 1&2, 2&3)\n" +
"  VIPINDI            (sio 'Number of Periods' - tumia namba tu)\n" +
"  MBINU ZA UJIFUNZAJI NA UFUNDISHAJI  (sio 'Teaching and Learning Methods')\n" +
"  ZANA ZA UJIFUNZAJI NA UFUNDISHAJI  (sio 'Teaching and Learning Resources')\n" +
"  ZANA ZA UPIMAJI    (sio 'Assessment Tools')\n" +
"  REJEA              (sio 'References')\n" +
"  MAONI              (sio 'Remarks')\n" +
"\n" +
"VALUES zote LAZIMA ziwe KISWAHILI TU:\n" +
"  UMAHIRI MKUU -> Mfano: Kumudu misingi ya awali ya kihisabati\n" +
"  UMAHIRI MAHUSUSI -> Mfano: Kuonesha uelewa wa dhana ya namba\n" +
"  SHUGHULI KUU -> Mfano: Kutambua namba za kirumi (hadi M)\n" +
"  SHUGHULI NDOGO -> Mfano: Mwanafunzi kutambua namba za kirumi (hadi M)\n" +
"  MWEZI -> JANUARI, FEBRUARI, MACHI, APRILI, MEI, JUNI, JULAI, AGOSTI, SEPTEMBA, OKTOBA, NOVEMBA, DESEMBA\n" +
"  WIKI -> namba tu: 1, 2, 3, 4, 1&2, 3&4\n" +
"  VIPINDI -> namba tu: 6, 4, 8\n" +
"  MBINU -> KISWAHILI: Nyimbo, Michezo, Maswali na majibu, Onesho mbinu\n" +
"  ZANA -> KISWAHILI: Kadi, Picha, Chati\n" +
"  ZANA ZA UPIMAJI -> KISWAHILI: Orodha hakiki, Dodoso, Hojaji\n" +
"  REJEA -> KISWAHILI: TIE (2023), Somo, darasa...\n" +
"  MAONI -> KISWAHILI\n" +
"\n" +
"KOSA KUBWA: Kama COLUMN NAME au VALUE yoyote iko kwa Kiingereza -> MAKOSA MAKUBWA!\n" +
"JSON NAMES na VALUES zote LAZIMA ziwe KISWAHILI KAMILI.\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
        )

    # ── AUTO-DETECT ──
    if 'primary' in school_level_lower:
        if subject_lower in ('english', 'english language'):
            return "LANGUAGE: Write ALL 12 fields in ENGLISH — this is an English subject for Primary school."
        else:
            return (
"\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"⚠️  KANUNI KAKAWA - AZIMIO LA KAZI KISWAHILI KAMILI ⚠️\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Hii ni shule ya MSINGI (Primary) - OUTPUT LAZIMA iwe AZIMIO LA KAZI kwa KISWAHILI KAMILI:\n" +
"\n" +
"COLUMN NAMES LAZIMA ziwe KISWAHILI (sio Kiingereza):\n" +
"  UMAHIRI MKUU | UMAHIRI MAHUSUSI |\n" +
"  SHUGHULI KUU ZA UJIFUNZAJI | SHUGHULI NDOGO ZA UJIFUNZAJI |\n" +
"  MWEZI | WIKI | VIPINDI |\n" +
"  MBINU ZA UJIFUNZAJI NA UFUNDISHAJI | ZANA ZA UJIFUNZAJI NA UFUNDISHAJI |\n" +
"  ZANA ZA UPIMAJI | REJEA | MAONI\n" +
"\n" +
"VALUES zote LAZIMA ziwe KISWAHILI TU:\n" +
"  MWEZI -> JANUARI, FEBRUARI, MACHI, APRILI, MEI, JUNI, JULAI, AGOSTI, SEPTEMBA, OKTOBA, NOVEMBA, DESEMBA\n" +
"  WIKI -> namba tu: 1, 2, 3, 4, 1&2 (sio 1st, 2nd, 3rd)\n" +
"  VIPINDI -> namba tu: 6, 4, 8\n" +
"  MBINU -> KISWAHILI: Nyimbo, Michezo, Maswali na majibu\n" +
"  ZANA -> KISWAHILI: Kadi, Picha, Chati\n" +
"KOSA: Kama COLUMN NAME au VALUE yoyote iko Kiingereza -> MAKOSA!\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
            )
    elif 'secondary' in school_level_lower or 'ordinary' in school_level_lower or 'advanced' in school_level_lower:
        if subject_lower in ('kiswahili', 'swahili'):
            return (
"\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"⚠️  KANUNI KAKAWA - AZIMIO LA KAZI KISWAHILI KAMILI ⚠️\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Hili ni somo la Kiswahili -> COLUMN NAMES na VALUES zote LAZIMA ziwe KISWAHILI KAMILI:\n" +
"\n" +
"COLUMN NAMES (sio Kiingereza):\n" +
"  UMAHIRI MKUU | UMAHIRI MAHUSUSI | SHUGHULI KUU ZA UJIFUNZAJI |\n" +
"  SHUGHULI NDOGO ZA UJIFUNZAJI | MWEZI | WIKI | VIPINDI |\n" +
"  MBINU ZA UJIFUNZAJI NA UFUNDISHAJI | ZANA ZA UJIFUNZAJI NA UFUNDISHAJI |\n" +
"  ZANA ZA UPIMAJI | REJEA | MAONI\n" +
"\n" +
"VALUES zote LAZIMA ziwe KISWAHILI TU - hakuna Kiingereza kinachokubalika.\n" +
"MWEZI -> JANUARI, FEBRUARI, MACHI, APRILI, MEI, JUNI, JULAI, AGOSTI, SEPTEMBA, OKTOBA, NOVEMBA, DESEMBA\n" +
"WIKI -> namba tu (1, 2, 3 au 1&2)\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
            )
        else:
            return "LANGUAGE: Write ALL 12 fields in ENGLISH — this is a Secondary school subject taught in English."
    return ""


def _get_lp_language_instruction(language_param, subject, school_level):
    """
    ULTRA-STRONG language instruction for Lesson Plan generation.
    Lists EVERY JSON field explicitly so the AI follows it 100%.
    """
    subject_lower = subject.lower()
    school_level_lower = (school_level or '').lower()

    # ── ENGLISH: force EVERY field to English ──
    if language_param == 'english':
        return (
("\n"
            "===============================================================\n"
            "🚨 LANGUAGE RULE — ALL JSON FIELDS IN ENGLISH 🚨\n"
            "===============================================================\n"
            "ALL fields in the JSON output below → ENGLISH ONLY:\n"
            "  main_competence, specific_competence, main_activity, specific_activity → ENGLISH\n"
            "  teaching_resources, references → ENGLISH\n"
            "  lesson_development[].stage → ENGLISH (Introduction/Competence Development/Design/Realisation)\n"
            "  lesson_development[].teaching_activities → ENGLISH\n"
            "  lesson_development[].learning_activities → ENGLISH\n"
            "  lesson_development[].assessment_criteria → ENGLISH\n"
            "  remarks → ENGLISH paragraph\n"
            "FAIL: If any field value is Swahili → WRONG output.\n"
            "===============================================================\n")
        )

    # ── KISWAHILI: ULTRA-STRONG - EVERY JSON field in Kiswahili ──
    elif language_param == 'kiswahili':
        return (
"\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"🚨 KANUNI KAKAWA YA LUGHA - LESSON PLAN JSON FIELDS ZOTE KWA KISWAHILI 🚨\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Unazalisha LESSON PLAN kwa KISWAHILI - KILA field VALUE LAZIMA iwe KISWAHILI TU:\n" +
"\n" +
"JSON field names (keys) zinaweza kubaki English, lakini VALUES zote LAZIMA ziwe KISWAHILI:\n" +
"\n" +
"  main_competence -> KISWAHILI (mf. 1.0 Mada Kuu - Maelezo ya kompetensia)\n" +
"  specific_competence -> KISWAHILI (mf. Kufikia mwisho wa mada, mwanafunzi aweze...)\n" +
"  main_activity -> KISWAHILI (mf. Kwa muda wa kipindi kimoja mwanafunzi aweze...)\n" +
"  specific_activity -> KISWAHILI (mf. Kufikia mwisho wa somo, mwanafunzi aweze...)\n" +
"  teaching_resources -> KISWAHILI (mf. Vitabu vya TIE, Chati, Kadi)\n" +
"  references -> KISWAHILI (mf. TET (2023). Hisabati darasa la nne. Tanzania: TET.)\n" +
"\n" +
"  lesson_development array -> STAGES ZOTE kwa KISWAHILI:\n" +
"    stage names: Utangulizi | Ukuzaji Kompetensia | Muundo | Utekelezaji\n" +
"      (sio 'Introduction', 'Competence Development', 'Design', 'Realisation')\n" +
"    teaching_activities -> KISWAHILI (shughuli za mwalimu)\n" +
"    learning_activities -> KISWAHILI (shughuli za wanafunzi)\n" +
"    assessment_criteria -> KISWAHILI (vigezo vya tathmini)\n" +
"\n" +
"  student_statistics -> VALUES KISWAHILI\n" +
"  remarks -> KISWAHILI (tafakari na mapendekezo kwa somo lijalo)\n" +
"\n" +
"KOSA KUBWA: Field VALUE yoyote iko Kiingereza -> MAKOSA MAKUBWA!\n" +
"JSON keys zinaweza kubaki English, lakini VALUES zote LAZIMA ziwe KISWAHILI KAMILI.\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
        )

    # ── AUTO-DETECT ──
    if 'primary' in school_level_lower:
        if subject_lower in ('english', 'english language'):
            return "LANGUAGE: Write ALL fields in ENGLISH — this is an English subject for Primary school."
        else:
            return (
"\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"🚨 KANUNI KAKAWA YA LUGHA - LESSON PLAN KWA KISWAHILI KAMILI 🚨\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Hii ni shule ya MSINGI (Primary) na somo si English -> LESSON PLAN kwa KISWAHILI KAMILI:\n" +
"\n" +
"JSON field VALUES zote LAZIMA ziwe KISWAHILI TU:\n" +
"  main_competence, specific_competence -> KISWAHILI\n" +
"  main_activity, specific_activity -> KISWAHILI\n" +
"  teaching_resources, references -> KISWAHILI\n" +
"  lesson_development[].stage -> Utangulizi | Ukuzaji Kompetensia | Muundo | Utekelezaji\n" +
"    teaching_activities -> KISWAHILI\n" +
"    learning_activities -> KISWAHILI\n" +
"    assessment_criteria -> KISWAHILI\n" +
"  remarks -> KISWAHILI\n" +
"\n" +
"KOSA: Field value yoyote iko Kiingereza -> MAKOSA!\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
            )
    elif 'secondary' in school_level_lower or 'ordinary' in school_level_lower or 'advanced' in school_level_lower:
        if subject_lower in ('kiswahili', 'swahili'):
            return (
                "\n"
                "\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"🚨 KANUNI KAKAWA YA LUGHA - LESSON PLAN KWA KISWAHILI KAMILI 🚨\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
"Hili ni somo la Kiswahili kwa shule ya SECONDARY -> LESSON PLAN values zote KISWAHILI:\n" +
"\n" +
"JSON field VALUES zote LAZIMA ziwe KISWAHILI TU (keys zinaweza kubaki English):\n" +
"  main_competence, specific_competence -> KISWAHILI\n" +
"  lesson_development[].stage -> Utangulizi | Ukuzaji Kompetensia | Muundo | Utekelezaji\n" +
"  teaching_activities, learning_activities, assessment_criteria -> KISWAHILI\n" +
"  remarks -> KISWAHILI\n" +
"\n" +
"KOSA: Value yoyote iko Kiingereza -> MAKOSA!\n" +
"!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
            )
        else:
            return "LANGUAGE: Write ALL fields in ENGLISH — this is a Secondary school subject taught in English."
    return ""


# =============================================================================
# SCHEME OF WORK
# =============================================================================

def generate_scheme_view(request):
    """Display scheme of work generator form — requires TLM registration."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        # Need to register first
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:generate_scheme')}")
    
    form = SchemeOfWorkForm()
    education_levels = _cached_education_levels()

    import json as _json
    classes_by_level = _cached_level_classes()

    # Filter subjects by education level (Primary → primary, Advanced → advanced, Ordinary → secondary)
    subjects_by_level = {
        lvl.id: _subjects_for_level(lvl.name)
        for lvl in education_levels
    }
    student = None
    school = None
    if request.user.is_authenticated and _is_curriculum_user(request.user):
        try:
            student = StudentTeacher.objects.select_related('selected_school').get(user=request.user)
            school = student.selected_school
            if not school:
                app = StudentApplication.objects.filter(student=student, status='approved').select_related('school').first()
                if app:
                    school = app.school
        except StudentTeacher.DoesNotExist:
            pass

    # Get teacher info for auto-fill
    teacher_name = teacher.full_name if teacher else ''
    teacher_school_name = teacher.school.name if teacher and teacher.school else ''
    teacher_school_level = teacher.school.level if teacher and teacher.school else ''
    teacher_subject_id = teacher.subject.id if teacher and teacher.subject else ''
    teacher_subject_name = teacher.subject.name if teacher and teacher.subject else ''
    teacher_subject_level = teacher.subject.level if teacher and teacher.subject else ''
    teacher_class_name = teacher.class_name if teacher else ''
    teacher_stream = teacher.stream if teacher else ''
    teacher_total_boys = teacher.total_boys if teacher else 0
    teacher_total_girls = teacher.total_girls if teacher else 0

    return render(request, 'curriculum/generate_scheme.html', {
        'form': form,
        'education_levels': education_levels,
        'classes_by_level_json': _json.dumps(classes_by_level),
        'subjects_by_level_json': _json.dumps(subjects_by_level),
        'student': student,
        'school': school,
        'teacher': teacher,
        'teacher_name': teacher_name,
        'teacher_school_name': teacher_school_name,
        'teacher_school_level': teacher_school_level,
        'teacher_subject_id': teacher_subject_id,
        'teacher_subject_name': teacher_subject_name,
        'teacher_subject_level': teacher_subject_level,
        'teacher_class_name': teacher_class_name,
        'teacher_stream': teacher_stream,
        'teacher_total_boys': teacher_total_boys,
        'teacher_total_girls': teacher_total_girls,
    })


@csrf_exempt
def ajax_generate_scheme(request):
    """
    Generate a Scheme of Work using AI with PARALLEL AI calls.
    All month groups are generated simultaneously via ThreadPoolExecutor,
    cutting total wait time from ~2-3 minutes to ~40-60 seconds.
    Returns the complete data synchronously (no task_id polling needed).
    """
    if client is None:
        return JsonResponse({
            'success': False,
            'error': 'Huduma ya AI haitumiki. Ufunguo wa API haujawekwa.'
        }, status=503)

    if request.method != 'POST':
        return JsonResponse({'success': False}, status=400)

    try:
        data = json.loads(request.body)

        education_level = data.get('education_level', '')
        class_name = data.get('class_name', '')
        stream = data.get('stream', '')
        subject = data.get('subject', '')
        term = data.get('term', 'I')
        year = data.get('year', str(datetime.now().year))
        syllabus = data.get('syllabus', 'New Syllabus')
        total_weeks = int(data.get('total_weeks', 12))
        periods_per_week = int(data.get('periods_per_week', 8))
        start_date = data.get('start_date', '')
        end_date = data.get('end_date', '')
        teacher_name = data.get('teacher_name', '')
        school_name = data.get('school_name', '')
        reference_source = data.get('reference_source', '')
        breaks = data.get('breaks', [])
        force_regenerate = bool(data.get('force_regenerate', False))
        # ── Muundo / Format: 'table' (jedwali) au 'notable' (bila jedwali — VETA) ──
        _scheme_format = data.get('format', 'table')
        if _scheme_format not in ('table', 'notable'):
            _scheme_format = 'table'
        # ── Language: manual selection (english/kiswahili) or auto-detect ──
        _lang_tlm = get_tlm_teacher(request)
        _scheme_language = data.get('language', getattr(_lang_tlm, 'preferred_language', 'auto') if _lang_tlm else 'auto')
        _school_level = _lang_tlm.school.level if _lang_tlm and _lang_tlm.school else ''
        language_instruction = _get_language_instruction(_scheme_language, subject, _school_level)

        # ── Reuse cached scheme (instant) unless force_regenerate ──
        if not force_regenerate:
            try:
                import hashlib as _hl
                _cache_key = 'sch:' + _hl.md5(json.dumps({
                    'el': education_level, 'cls': class_name, 'str': stream,
                    'subj': subject, 'term': term, 'yr': year, 'wk': total_weeks,
                    'ppw': periods_per_week, 'fmt': _scheme_format,
                    'lang': _scheme_language, 'ref': reference_source,
                    'syll': syllabus,
                }, sort_keys=True).encode()).hexdigest()
                _cached = cache.get(_cache_key)
                if _cached and isinstance(_cached, dict) and _cached.get('data'):
                    return JsonResponse({'success': True, 'data': _cached['data'],
                                         'saved_id': _cached.get('saved_id'),
                                         'groups': _cached.get('groups', []),
                                         'format': _cached.get('format', _scheme_format),
                                         'cached': True})
            except Exception as _ce:
                logger.warning(f"[Scheme] cache lookup failed: {_ce}")

        full_class_name = f"{class_name}{stream}" if stream else class_name

        # ── Adopt text from reference PDF (kitabu) ──
        _ref_title, _ref_text = '', ''
        try:
            # reference_source may be a Textbook id
            if reference_source and str(reference_source).isdigit():
                from field_app.models import Textbook
                tb = Textbook.objects.filter(id=int(reference_source)).first()
                if tb and tb.file:
                    _ref_text = _pdf_excerpt_for_topic(tb.file, subject, '')
                    _ref_title = tb.title
            if not _ref_text:
                _lvl_code = (education_level or '').strip().lower()
                if 'primary' in _lvl_code:
                    _lvl_code = 'primary'
                elif 'advanced' in _lvl_code:
                    _lvl_code = 'advanced'
                elif 'technical' in _lvl_code or 'veta' in _lvl_code:
                    _lvl_code = 'technical'
                else:
                    _lvl_code = 'ordinary'
                _ref_title, _ref_text = _gather_reference_text(subject, class_name, _lvl_code, '', '')
        except Exception as _re:
            logger.warning(f"[Scheme] ref gather failed: {_re}")
        _ref_block = ''
        if _ref_text:
            _ref_block = (f"SOURCE MATERIAL — EXCERPT FROM \"{_ref_title}\" (kitabu/notes halisi):\n"
                          f"<excerpt>\n{_ref_text}\n</excerpt>\n"
                          "Use this source as your PRIMARY teaching reference: follow its syllabus coverage, "
                          "definitions, notation and worked examples. Rewrite in your own teacher voice — "
                          "do NOT copy passages word-for-word, but ADOPT the content, topics and examples.\n\n")

        ref_text = (_ref_block + (f"\nReference source: {reference_source}" if reference_source else '')).strip()

        # ── Reuse saved scheme (instant) unless force_regenerate ──
        _force = force_regenerate
        if not _force:
            try:
                from field_app.models import SchemeOfWork, Subject, StudentTeacher
                subj_obj = Subject.objects.filter(name__iexact=subject).first()
                if subj_obj:
                    existing = None
                    if user_id:
                        try:
                            student = StudentTeacher.objects.get(user_id=user_id)
                            existing = (SchemeOfWork.objects
                                        .filter(student=student, subject=subj_obj, term=term, year=int(year))
                                        .order_by('-updated_at').first())
                        except StudentTeacher.DoesNotExist:
                            pass
                    if existing is None and school_id and teacher_name:
                        existing = (SchemeOfWork.objects
                                    .filter(school_id=school_id, subject=subj_obj, term=term, year=int(year), teacher_name=teacher_name)
                                    .order_by('-updated_at').first())
                    if existing and existing.scheme_data:
                        return JsonResponse({
                            'success': True,
                            'data': existing.scheme_data,
                            'saved_id': existing.id,
                            'groups': [],
                            'format': existing.format or _scheme_format,
                            'cached': True,
                        })
            except Exception as _e:
                logger.warning(f"[Scheme] reuse lookup failed: {_e}")

        # ── school_id and user_id for saving ──
        school_id = None
        user_id = None
        if request.user.is_authenticated and _is_curriculum_user(request.user):
            user_id = request.user.id
            try:
                student = StudentTeacher.objects.get(user=request.user)
                if student.selected_school:
                    school_id = student.selected_school.id
            except StudentTeacher.DoesNotExist:
                pass
        elif _lang_tlm:
            if _lang_tlm.school:
                school_id = _lang_tlm.school.id

        # ── Compute month groups ──
        # Primary/Secondary/VETA: mwaka huanza Januari hadi Novemba (miezi 1-11).
        # Advanced (A-Level): mwaka wa masomo huanza Julai hadi Juni mwakani (7-6).
        import calendar as _cal
        _is_advanced = 'advanced' in str(education_level or '').lower()
        if _is_advanced:
            term_groups_map = {
                'Full Year': [['JULY', 'AUGUST', 'SEPTEMBER'], ['OCTOBER', 'NOVEMBER', 'DECEMBER'], ['JANUARY', 'FEBRUARY', 'MARCH'], ['APRIL', 'MAY', 'JUNE']],
                'I': [['JULY', 'AUGUST', 'SEPTEMBER'], ['OCTOBER', 'NOVEMBER', 'DECEMBER']],
                'II': [['JANUARY', 'FEBRUARY', 'MARCH'], ['APRIL', 'MAY', 'JUNE']],
                'III': [['FEBRUARY', 'MARCH'], ['APRIL', 'MAY', 'JUNE']],
            }
        else:
            term_groups_map = {
                'Full Year': [['JANUARY', 'FEBRUARY', 'MARCH'], ['APRIL', 'MAY', 'JUNE'], ['JULY', 'AUGUST', 'SEPTEMBER'], ['OCTOBER', 'NOVEMBER']],
                'I': [['JANUARY', 'FEBRUARY', 'MARCH'], ['APRIL', 'MAY', 'JUNE']],
                'II': [['JULY', 'AUGUST', 'SEPTEMBER'], ['OCTOBER', 'NOVEMBER']],
                'III': [['AUGUST', 'SEPTEMBER'], ['OCTOBER', 'NOVEMBER']],
            }
        month_groups = term_groups_map.get(term, term_groups_map.get('Full Year'))
        total_groups = len(month_groups)

        # ── Breaks by month ──
        _all_month_names = []
        for grp in month_groups:
            _all_month_names.extend(grp)
        breaks_by_month = {m: [] for m in _all_month_names}
        if breaks:
            for b in breaks:
                start_str = b.get('start', '')
                if start_str:
                    try:
                        start_dt_brk = datetime.strptime(start_str, '%Y-%m-%d')
                        brk_month_name = _cal.month_name[start_dt_brk.month].upper()
                        if brk_month_name in _all_month_names:
                            breaks_by_month[brk_month_name].append(b)
                    except (ValueError, IndexError):
                        pass

        # ── Build a SINGLE prompt covering ALL months ──
        all_months_flat = []
        for grp in month_groups:
            all_months_flat.extend(grp)
        all_months_str = ', '.join(all_months_flat)
        # If Kiswahili mode, use Swahili month names
        if _is_kiswahili_mode(_scheme_language, subject, _school_level):
            all_months_str_sw = ', '.join(SWAHILI_MONTHS.get(m, m) for m in all_months_flat)
        else:
            all_months_str_sw = all_months_str
        rows_per_month = max(2, 10 // max(1, len(all_months_flat)))  # Compact AI output, expanded by Python

        scope_lines = [
            f"MONTHS TO COVER: {all_months_str_sw}",
            f"TOTAL WEEKS: {total_weeks}",
            f"START FROM the FIRST topics in the syllabus for {subject} {full_class_name}",
            f"Progress through the syllabus TOPIC BY TOPIC across all months.",
            f"Generate {rows_per_month}+ rows for EACH month listed above.",
            f"Do NOT skip any month.",
        ]

        # Add breaks
        for m in all_months_flat:
            month_breaks = breaks_by_month.get(m, [])
            for b in month_breaks:
                b_name = b.get('name', 'Break')
                b_start = b.get('start', '')
                b_end = b.get('end', '')
                scope_lines.append(
                    f"  INCLUDE a BREAK ROW for '{b_name.upper()} ({b_start} - {b_end})' in {m}."
                )

        scope_text = '\n'.join(scope_lines)

        prompt = f"""You are a Tanzanian TIE/SEQUIP curriculum expert. Generate a Scheme of Work in TAMISEMI format.

TEACHER: {teacher_name or '____________________'}
SCHOOL: {school_name or '____________________'}
SUBJECT: {subject}
CLASS: {full_class_name}
TERM: {term} | YEAR: {year}
SYLLABUS: {syllabus} | WEEKS: {total_weeks} | PERIODS/WEEK: {periods_per_week}{ref_text}
{language_instruction}

MONTHS: {all_months_str_sw}
Generate {rows_per_month}+ rows PER month covering the full syllabus from start to end.
{scope_text}

OUTPUT: JSON array only. Each object must use the EXACT column names specified by the LANGUAGE instruction above. If Kiswahili -> use KISWAHILI column names. If English -> use English column names.

RULES:
- Real TIE competences, numbered (1.0, 2.1 etc)
- (a)/(b)/(c) each on its OWN separate row (do NOT combine)
- ALL 12 field values MUST follow the LANGUAGE instruction above
- ALL text values → MUST be in the language specified above by LANGUAGE instruction
- ALL 12 column names MUST be in the LANGUAGE specified above
- ALL 12 field values MUST be in the LANGUAGE specified above
- NO arrays inside values, only strings
- Return ONLY the JSON array. No other text.

!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
⚠️  LANGUAGE CHECK: EVERY field above must be in the language specified by LANGUAGE instruction.
    If Kiswahili -> ALL column names AND values = KISWAHILI
    If English -> ALL column names AND values = ENGLISH
    If ANY field is in the wrong language -> WRONG OUTPUT!
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"""

        # ── Make a SINGLE AI call (no parallelism) ──
        logger.info(f"[Scheme] Starting single AI call for {len(all_months_flat)} months...")
        all_scheme_data, response_text = _generate_scheme_batch(prompt)

        if not all_scheme_data:
            raise RuntimeError("AI failed to generate scheme data")

        logger.info(f"[Scheme] AI returned {len(all_scheme_data)} rows")

        # ── Expand rows: AI generates compact, Python expands for big document ──
        expanded_count = len(all_scheme_data)
        all_scheme_data = _expand_scheme_rows(all_scheme_data, advanced=_is_advanced)
        logger.info(f"[Scheme] Expanded from {expanded_count} to {len(all_scheme_data)} rows")

        # ── If Kiswahili mode, convert keys back to Swahili ──
        if _is_kiswahili_mode(_scheme_language, subject, _school_level):
            all_scheme_data = _to_swahili_keys(all_scheme_data)

        # ── Validate months ──
        expected_months = set(all_months_flat)
        present_months = set()
        for row in all_scheme_data:
            mth = (row.get('Month') or '').strip().upper()
            if mth:
                present_months.add(mth)
        missing_months = expected_months - present_months
        if missing_months:
            # Hakuna mistari ya kujaza (filler). Zamani hapa kulikuwa na
            # "Endelea na mada ya silabasi" + "WIKI: 1-4" ambayo ilifika kwenye
            # PDF kama mada halisi. Sasa tunaacha nafasi tupu na kuandika log.
            logger.warning(
                "[Scheme] AI missed months, left empty instead of filler: %s",
                sorted(missing_months),
            )

        # ── Save to DB ──
        saved_id = None
        try:
            from field_app.models import School, StudentTeacher, Subject, SchemeOfWork
            school = None
            student = None
            if school_id:
                try:
                    school = School.objects.get(id=school_id)
                except School.DoesNotExist:
                    pass
            if user_id:
                try:
                    student = StudentTeacher.objects.get(user_id=user_id)
                    if student.selected_school:
                        school = student.selected_school
                except StudentTeacher.DoesNotExist:
                    pass
            if school:
                level_map = {'primary school': 'primary', 'ordinary level': 'ordinary', 'advanced level': 'advanced', 'technical / veta': 'technical', 'technical': 'technical'}
                edu_level = level_map.get((education_level or '').lower(), 'ordinary')
                subj_obj = Subject.objects.filter(name__iexact=subject).first()
                if subj_obj:
                    start_dt = None
                    end_dt_obj = None
                    if start_date:
                        try:
                            from datetime import date as _dt
                            start_dt = _dt.fromisoformat(start_date)
                        except Exception:
                            pass
                    if end_date:
                        try:
                            from datetime import date as _dt
                            end_dt_obj = _dt.fromisoformat(end_date)
                        except Exception:
                            pass
                    defaults = {
                        'school': school,
                        'education_level': edu_level,
                        'class_name': class_name,
                        'syllabus': syllabus,
                        'total_weeks': int(total_weeks),
                        'periods_per_week': int(periods_per_week),
                        'start_date': start_dt,
                        'end_date': end_dt_obj,
                        'teacher_name': teacher_name,
                        'reference_source': reference_source,
                        'breaks': breaks,
                        'scheme_data': all_scheme_data,
                        'format': _scheme_format,
                        'generated_by_ai': True,
                    }
                    if student:
                        scheme_obj, _ = SchemeOfWork.objects.update_or_create(
                            student=student, subject=subj_obj, term=term, year=int(year),
                            defaults=defaults,
                        )
                    else:
                        scheme_obj = SchemeOfWork.objects.create(student=None, **defaults)
                    saved_id = scheme_obj.id
                    cache.delete('curriculum_landing_stats')
        except Exception as save_err:
            logger.warning(f"[Scheme] Save error (non-fatal): {save_err}")

        logger.info(f"[Scheme] DONE: {len(all_scheme_data)} rows from single AI call")

        # ── Cache the result for instant reuse ──
        try:
            import hashlib as _hl
            _cache_key = 'sch:' + _hl.md5(json.dumps({
                'el': education_level, 'cls': class_name, 'str': stream,
                'subj': subject, 'term': term, 'yr': year, 'wk': total_weeks,
                'ppw': periods_per_week, 'fmt': _scheme_format,
                'lang': _scheme_language, 'ref': reference_source,
                'syll': syllabus,
            }, sort_keys=True).encode()).hexdigest()
            cache.set(_cache_key, {
                'data': all_scheme_data, 'saved_id': saved_id,
                'groups': [','.join(grp) for grp in month_groups],
                'format': _scheme_format,
            }, 60 * 60 * 24 * 7)
        except Exception:
            pass

        return JsonResponse({
            'success': True,
            'data': all_scheme_data,
            'saved_id': saved_id,
            'groups': [','.join(grp) for grp in month_groups],
            'format': _scheme_format,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        logger.error(f"[Scheme] Fatal: {type(e).__name__}: {str(e)[:300]}")
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


# =============================================================================
# AJAX: Get Scheme generation progress (legacy stub)
# =============================================================================

def ajax_get_scheme_progress(request):
    """Legacy stub - no longer needed since parallel calls return synchronously."""
    return JsonResponse({'status': 'done', 'current': 1, 'total': 1})


def ajax_get_scheme_result(request):
    """Legacy stub - no longer needed."""
    return JsonResponse({'success': False, 'error': 'No task'}, status=404)


# =============================================================================
# PER-TEACHER PDF VISUAL PROFILE — kila mwalimu apate mwonekano wake wa kudumu
# (deterministic) ili PDF za Scheme / Lesson Plan zionekane kama zimetengenezwa
# na watu tofauti, huku format na muundo wa TAMISEMI ukibaki ule ule.
#
# Seed inatokana na utambulisho wa mwalimu (id + namba ya simu + jina) pamoja
# na somo na darasa — kwa hiyo mwalimu mmoja daima anapata profile ile ile,
# lakini walimu wawili tofauti (hata wa somo moja) wanapata mwonekano tofauti.
# =============================================================================

_PDF_PALETTES = [
    # (primary, accent, accent_dark, stripe, border, light_bg)
    ('#0A2B5E', '#C8900A', '#A67B07', '#EBF0FB', '#9BAAC4', '#FAFBFD'),  # Navy & Gold (classic)
    ('#1E4D2B', '#B8860B', '#96640A', '#EBF4EC', '#8FB08F', '#F7FBF7'),  # Forest & Amber
    ('#4A1D24', '#C19A5B', '#9A7B4B', '#F9EEF0', '#C09A9A', '#FEF8F8'),  # Maroon & Tan
    ('#2D3748', '#9CA3AF', '#6B7280', '#EDEFF3', '#AAB2BF', '#F8F9FA'),  # Charcoal & Silver
    ('#0F4C5C', '#D4A017', '#B8860B', '#E8F4F6', '#8FB6BE', '#F4FAFB'),  # Teal & Amber
    ('#4C1D95', '#C8900A', '#A67B07', '#F1EBFA', '#B7A6D9', '#FAF7FE'),  # Purple & Gold
    ('#1A365D', '#2B6CB0', '#2C5282', '#E8EFF7', '#8FA8C8', '#F6F9FD'),  # Midnight Blue
    ('#78350F', '#D97706', '#B45309', '#FEF3C7', '#FCD34D', '#FFFBEB'),  # Brown & Amber
]

_PDF_BODY_FONTS = ['Helvetica', 'Times-Roman', 'Courier']
_PDF_HEAD_FONTS = ['Helvetica-Bold', 'Times-Bold', 'Courier-Bold']


def _pdf_profile_seed(teacher, subject='', class_name=''):
    """Stable numeric seed kwa mwalimu + somo + darasa (deterministic)."""
    import hashlib
    parts = '|'.join([
        str(getattr(teacher, 'id', '') or ''),
        str(getattr(teacher, 'phone_number', '') or ''),
        str(getattr(teacher, 'full_name', '') or ''),
        subject or '',
        class_name or '',
    ])
    return int(hashlib.md5(parts.encode('utf-8')).hexdigest()[:8], 16)


# Official PDFs use ONE standard: black & white, serif (handover §1 / §7).
# The legacy colour themes stay in the code so old documents keep rendering,
# but every palette is forced to greyscale before it is used.
_BW_PALETTE = {
    'primary': '#000000',
    'accent': '#000000',
    'accent_dark': '#000000',
    'stripe': '#EDEDED',
    'border': '#000000',
    'light_bg': '#FFFFFF',
    'cover_bg': '#FFFFFF',
    'header_bg': '#E8E8E8',
    'text': '#000000',
}


def _force_bw(palette):
    """Force a PDF colour palette to black & white (no gradients, no gold)."""
    for key, hexv in _BW_PALETTE.items():
        if key in palette:
            try:
                palette[key] = colors.HexColor(hexv)
            except Exception:
                palette[key] = hexv
    return palette


def _pdf_visual_profile(teacher, subject='', class_name=''):
    """Chagua palette, fonts, mpangilio wa kichwa na sura ya cover kwa mwalimu huyu.

    Returns dict:
      palette      — rangi (primary/accent/accent_dark/stripe/border/light_bg)
      font_body    — font ya maandishi ya kawaida (Helvetica/Times-Roman/Courier)
      font_head    — font ya vichwa (Helvetica-Bold/Times-Bold/Courier-Bold)
      header_style — 0..7 (variant za mpangilio wa kichwa cha TAMISEMI)
      cover_style  — 0: double+corners, 1: double plain, 2: single border
      font_size    — 8.0 au 8.5 (tofauti ndogo ya ukubwa)
    """
    seed = _pdf_profile_seed(teacher, subject, class_name)
    palette = _PDF_PALETTES[seed % len(_PDF_PALETTES)]
    body_idx = (seed // 7) % len(_PDF_BODY_FONTS)
    return {
        'palette': {
            'primary': colors.HexColor(palette[0]),
            'accent': colors.HexColor(palette[1]),
            'accent_dark': colors.HexColor(palette[2]),
            'stripe': colors.HexColor(palette[3]),
            'border': colors.HexColor(palette[4]),
            'light_bg': colors.HexColor(palette[5]),
        },
        'font_body': _PDF_BODY_FONTS[body_idx],
        'font_head': _PDF_HEAD_FONTS[body_idx],
        'header_style': (seed // 11) % 8,
        'cover_style': (seed // 13) % 3,
        'font_size': 8.0 if (seed // 17) % 2 == 0 else 8.5,
    }


def _is_veta_level(teacher, education_level='', fmt=''):
    """Je mwalimu/darasa hili ni VETA (Technical)?

    Mistari ya pambizo (margin frame) inabaki BLACK kwa VETA pekee;
    level zingine (Primary/Ordinary/Advanced) zinapata rangi za theme.
    Inatambua VETA kutoka: education_level (jina au choice), format ya
    E-Logbook ('notable'), au somo la mwalimu lenyewe (level='technical').
    """
    lvl = str(education_level or '').lower()
    if any(k in lvl for k in ('veta', 'technical', 'ufundi')):
        return True
    if fmt and str(fmt).lower() == 'notable':
        return True
    if teacher is not None:
        try:
            if teacher.subject_id and getattr(teacher.subject, 'level', '') == 'technical':
                return True
        except Exception:
            pass
    return False


def download_scheme_pdf(request):
    """Generate PDF ya Scheme of Work."""
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)

    data = json.loads(request.body)
    scheme_data = data.get('scheme_data') or []
    subject = str(data.get('subject', '') or '')
    class_name = str(data.get('class_name', '') or '')
    term = str(data.get('term', '') or '')
    year = str(data.get('year', '') or '')
    syllabus = str(data.get('syllabus', '') or '')
    teacher_name = str(data.get('teacher_name', '') or '')
    school_name = str(data.get('school_name', '') or '')
    total_weeks = str(data.get('total_weeks', '') or '')
    education_level = str(data.get('education_level', '') or '')
    # ── Muundo / Format: 'table' (jedwali) au 'notable' (bila jedwali — VETA) ──
    fmt = str(data.get('format', 'table')).lower()
    if fmt not in ('table', 'notable'):
        fmt = 'table'

    # ── Handwritten mode: PDF ionekane kama iliandikwa kwa mkono ──
    handwritten = bool(data.get('handwritten'))

    # ── Sanitize scheme_data: lazima iwe list ya dicts zenye keys ──
    if not isinstance(scheme_data, list):
        scheme_data = []
    scheme_data = [r for r in scheme_data if isinstance(r, dict) and r]

    # Normalize Swahili keys to English for PDF processing
    was_swahili = _has_swahili_keys(scheme_data)
    if was_swahili:
        scheme_data = _normalize_scheme_keys(scheme_data)

    # Coerce every value to string (Paragraph inaanguka kwa None)
    for _row in scheme_data:
        for _k in list(_row.keys()):
            if _row[_k] is None:
                _row[_k] = ''
            elif not isinstance(_row[_k], str):
                _row[_k] = str(_row[_k])

    # ── Get teacher theme for PDF ──
    teacher = get_tlm_teacher(request)
    theme_name = getattr(teacher, 'theme', 'classic') if teacher else 'classic'
    
    THEMES = {
        'classic': {
            'primary': colors.HexColor('#0A2B5E'),
            'accent': colors.HexColor('#C8900A'),
            'accent_dark': colors.HexColor('#A67B07'),
            'stripe': colors.HexColor('#EBF0FB'),
            'border': colors.HexColor('#9BAAC4'),
            'light_bg': colors.HexColor('#FAFBFD'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'tanzania': {
            'primary': colors.HexColor('#1E7A34'),
            'accent': colors.HexColor('#F5C518'),
            'accent_dark': colors.HexColor('#D4A000'),
            'stripe': colors.HexColor('#EBF8F0'),
            'border': colors.HexColor('#6BA87B'),
            'light_bg': colors.HexColor('#F5FBF7'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'ocean': {
            'primary': colors.HexColor('#1A365D'),
            'accent': colors.HexColor('#0EA5E9'),
            'accent_dark': colors.HexColor('#0284C7'),
            'stripe': colors.HexColor('#E8F4FD'),
            'border': colors.HexColor('#7FB8D9'),
            'light_bg': colors.HexColor('#F4F9FD'),
            'font_size': 8.0,
            'border_width': 2.5,
        },
        'royal': {
            'primary': colors.HexColor('#4C1D95'),
            'accent': colors.HexColor('#EC4899'),
            'accent_dark': colors.HexColor('#DB2775'),
            'stripe': colors.HexColor('#F3EEFB'),
            'border': colors.HexColor('#B794D4'),
            'light_bg': colors.HexColor('#FAF5FF'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'executive': {
            'primary': colors.HexColor('#1F2937'),
            'accent': colors.HexColor('#9CA3AF'),
            'accent_dark': colors.HexColor('#6B7280'),
            'stripe': colors.HexColor('#F0F1F3'),
            'border': colors.HexColor('#B0B5BD'),
            'light_bg': colors.HexColor('#F8F9FA'),
            'font_size': 8.5,
            'border_width': 2.0,
        },
        'sunset': {
            'primary': colors.HexColor('#C2410C'),
            'accent': colors.HexColor('#FB923C'),
            'accent_dark': colors.HexColor('#EA580C'),
            'stripe': colors.HexColor('#FFF7ED'),
            'border': colors.HexColor('#FDBA74'),
            'light_bg': colors.HexColor('#FFF7ED'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'forest': {
            'primary': colors.HexColor('#065F46'),
            'accent': colors.HexColor('#34D399'),
            'accent_dark': colors.HexColor('#059669'),
            'stripe': colors.HexColor('#ECFDF5'),
            'border': colors.HexColor('#6EE7B7'),
            'light_bg': colors.HexColor('#F0FDF4'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'midnight': {
            'primary': colors.HexColor('#1E1B4B'),
            'accent': colors.HexColor('#6366F1'),
            'accent_dark': colors.HexColor('#4F46E5'),
            'stripe': colors.HexColor('#EEF2FF'),
            'border': colors.HexColor('#A5B4FC'),
            'light_bg': colors.HexColor('#F8FAFC'),
            'font_size': 8.0,
            'border_width': 2.5,
        },
        'cherry': {
            'primary': colors.HexColor('#9B1C1C'),
            'accent': colors.HexColor('#F43F5E'),
            'accent_dark': colors.HexColor('#E11D48'),
            'stripe': colors.HexColor('#FFF1F2'),
            'border': colors.HexColor('#FDA4AF'),
            'light_bg': colors.HexColor('#FFF5F6'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'safari': {
            'primary': colors.HexColor('#78350F'),
            'accent': colors.HexColor('#D97706'),
            'accent_dark': colors.HexColor('#B45309'),
            'stripe': colors.HexColor('#FFFBEB'),
            'border': colors.HexColor('#FCD34D'),
            'light_bg': colors.HexColor('#FFFBEB'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'dawn': {
            'primary': colors.HexColor('#7E22CE'),
            'accent': colors.HexColor('#D946EF'),
            'accent_dark': colors.HexColor('#C026D3'),
            'stripe': colors.HexColor('#FAF5FF'),
            'border': colors.HexColor('#D8B4FE'),
            'light_bg': colors.HexColor('#FDF4FF'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
    }
    T = THEMES.get(theme_name, THEMES['classic'])
    _force_bw(T)  # official documents: black & white only

    # ── Mwonekano wa kudumu wa mwalimu (PDF zionekane kama za watu tofauti) ──
    # Mwalimu aliye na theme maalum anaheshimiwa; aliye kwenye classic (default)
    # anapata palette yake binafsi kutoka profile. Fonts, mpangilio wa kichwa na
    # sura ya cover hubadilika kwa kila mwalimu — format ya TAMISEMI inabaki.
    _prof = _pdf_visual_profile(teacher, subject, class_name)
    if theme_name == 'classic':
        T = {**T, **_prof['palette']}
        _fs = _prof['font_size']
    else:
        _fs = T.get('font_size', 8.5)
    _force_bw(T)  # the per-teacher palette must stay black & white too
    NAVY = T['primary']
    GOLD = T['accent']
    DARK_GOLD = T['accent_dark']
    STRIPE = T['stripe']
    BORDER = T['border']
    _BODY_FONT = _prof['font_body']
    _HEAD_FONT = _prof['font_head']
    _header_style = _prof['header_style']
    _cover_style = _prof['cover_style']
    # VETA → mistari ya pambizo black; level zingine → rangi za theme (kama mwanzo)
    _is_veta = _is_veta_level(teacher, education_level, fmt)

    # Handwritten mode → tumia font ya mkono, wino wa bluu, karatasi plain
    _ink = colors.HexColor('#1e3a8a')
    _hdr_text = colors.white
    _body_text = colors.black
    _hdr_bg = NAVY
    _muted = colors.HexColor('#555555')
    _tilt = 0
    if handwritten and _HANDWRITING_AVAILABLE:
        _BODY_FONT, _HEAD_FONT = _pick_handwriting_fonts(teacher)
        NAVY = _ink
        GOLD = _ink
        DARK_GOLD = _ink
        STRIPE = colors.white
        LIGHT = colors.white
        BORDER = _ink
        _hdr_text = _ink
        _body_text = _ink
        _muted = _ink
        _hdr_bg = colors.white
        _is_veta = False
        _tilt = ((_handwriting_seed(teacher) % 7) - 3) * 0.15
        _fs = max(_fs, 11)
        _header_style = (_pdf_profile_seed(teacher, '', '') // 11) % 8
        _cover_style = (_pdf_profile_seed(teacher, '', '') // 13) % 3
    _HandwrittenTable._hw_wobble = 0.6 if (handwritten and _HANDWRITING_AVAILABLE) else 0.0

    # ── Create Tanzania flag watermark ──
    _tz_watermark = None
    if PILImage:
        try:
            _flag_path = os.path.join(os.path.dirname(__file__), 'static', 'curriculum', 'tz_flag.png')
            if os.path.exists(_flag_path):
                _pil_img = PILImage.open(_flag_path).convert('RGBA')
                _r, _g, _b, _a = _pil_img.split()
                _new_a = _a.point(lambda x: int(x * 0.10))
                _faded = PILImage.merge('RGBA', (_r, _g, _b, _new_a))
                _buf = BytesIO()
                _faded.save(_buf, format='PNG')
                _buf.seek(0)
                _tz_watermark = _buf
        except Exception:
            pass

    # ── Cover page: professional border drawing ──
    def _scheme_cover(can, doc_obj):
        """Draw border frame with flag watermark. VETA → mistari black; level
        zingine → rangi za theme (kama mwanzo). Sura: 0=double+corners,
        1=double plain, 2=single."""
        if handwritten and _HANDWRITING_AVAILABLE:
            _pw = doc_obj.pagesize[0]; _ph = doc_obj.pagesize[1]
            can.translate(_pw/2, _ph/2)
            can.rotate(_tilt)
            can.translate(-_pw/2, -_ph/2)
        can.saveState()
        pw = doc_obj.pagesize[0]
        ph = doc_obj.pagesize[1]
        # ── Mistari ya pambizo (margin frame) — VETA: black; zingine: theme colors ──
        _frame = colors.black if _is_veta else GOLD
        _frame_inner = colors.black if _is_veta else NAVY
        if _cover_style == 2:
            # Single border (rahisi)
            can.setStrokeColor(_frame)
            can.setLineWidth(2.5)
            can.rect(12, 12, pw - 24, ph - 24)
        else:
            # Double border (outer thick + inner thin) — style 0 na 1
            can.setStrokeColor(_frame)
            can.setLineWidth(3.5)
            can.rect(12, 12, pw - 24, ph - 24)
            can.setStrokeColor(_frame_inner)
            can.setLineWidth(1.5)
            can.rect(18, 18, pw - 36, ph - 36)
            # Top accent bar
            can.setStrokeColor(_frame)
            can.setLineWidth(4)
            can.line(18, ph - 55, pw - 18, ph - 55)
            # Bottom accent bar
            can.line(18, 55, pw - 18, 55)
            if _cover_style == 0:
                # Corner squares (style 0 pekee)
                can.setFillColor(_frame)
                can.rect(18, ph - 26, 14, 8, fill=1, stroke=0)
                can.rect(pw - 32, ph - 26, 14, 8, fill=1, stroke=0)
                can.rect(18, 18, 14, 8, fill=1, stroke=0)
                can.rect(pw - 32, 18, 14, 8, fill=1, stroke=0)
        # ── Draw Tanzania flag watermark ──
        if _tz_watermark and not (handwritten and _HANDWRITING_AVAILABLE):
            try:
                _tz_watermark.seek(0)
                fw = pw * 0.50
                fh = fw * 2.0 / 3.0
                can.drawImage(_tz_watermark, pw/2 - fw/2, ph/2 - fh/2,
                              width=fw, height=fh, mask='auto')
            except Exception:
                pass
        can.restoreState()

    # ── Page header (appears from page 2 onwards) ──
    def _scheme_header(can, doc_obj):
        """Draw NAME OF SCHOOL / TEACHER header bar on pages 2+."""
        if handwritten and _HANDWRITING_AVAILABLE:
            _pw = doc_obj.pagesize[0]; _ph = doc_obj.pagesize[1]
            can.translate(_pw/2, _ph/2)
            can.rotate(_tilt)
            can.translate(-_pw/2, -_ph/2)
        can.saveState()
        can.setFont(_HEAD_FONT, 7)
        can.setFillColor(NAVY)
        pw = doc_obj.pagesize[0]
        ph = doc_obj.pagesize[1]
        # Row 1: School | Subject | Class
        can.drawString(18, ph - 18, f"NAME OF SCHOOL: {school_name or '____________________'}")
        can.drawCentredString(pw / 2, ph - 18, f"SUBJECT: {subject}")
        can.drawRightString(pw - 18, ph - 18, f"CLASS: {class_name}")
        # Row 2: Teacher | Term | Year
        can.drawString(18, ph - 30, f"TEACHER'S NAME: {teacher_name or '____________________'}")
        can.drawCentredString(pw / 2, ph - 30, f"TERM: {term}")
        can.drawRightString(pw - 18, ph - 30, f"YEAR: {year}")
        # Gold underline
        can.setStrokeColor(GOLD)
        can.setLineWidth(0.8)
        can.line(18, ph - 34, pw - 18, ph - 34)
        can.restoreState()

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4),
                            rightMargin=18, leftMargin=18, topMargin=40, bottomMargin=25)
    elements = []
    _emblem = _coat_of_arms_flowable()
    if _emblem is not None:
        elements.append(_emblem)

    # ── Cover page: decorative top lines ──
    elements.append(HRFlowable(width="100%", thickness=3, color=GOLD, spaceAfter=2))
    elements.append(HRFlowable(width="100%", thickness=1.5, color=NAVY, spaceAfter=12))

    _hw_indent = ((_handwriting_seed(teacher) % 4) if (handwritten and _HANDWRITING_AVAILABLE) else 0)
    _hw_lead = ((_handwriting_seed(teacher) // 7) % 3 if (handwritten and _HANDWRITING_AVAILABLE) else 0)
    cell_style = ParagraphStyle('SchCell', fontName=_BODY_FONT, fontSize=_fs,
                                leading=_fs + 3.5 + _hw_lead, textColor=_body_text,
                                leftIndent=_hw_indent, wordWrap='LTR')
    hdr_style = ParagraphStyle('SchHdr', fontName=_HEAD_FONT, fontSize=_fs,
                               leading=_fs + 3.5 + _hw_lead, textColor=_hdr_text,
                               leftIndent=_hw_indent, wordWrap='LTR', alignment=1)

    # ── TAMISEMI Header (centered, bold) — bilingual ──
    _pm = _tl("PRIME MINISTER'S OFFICE", was_swahili)
    _ralg = _tl("REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT", was_swahili)
    _sow_title = _tl("SCHEME OF WORK", was_swahili)
    
    # Visual style ya kichwa — inategemea profile ya mwalimu (mwonekano tofauti)
    _style_seed = _header_style
    if _style_seed == 0:
        # Classic centered
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1', fontName=_HEAD_FONT, fontSize=13, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(HRFlowable(width="50%", thickness=1, color=GOLD, spaceAfter=8))
    elif _style_seed == 1:
        # Gold background bar style
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1b', fontName=_HEAD_FONT, fontSize=14, alignment=1,
                           textColor=GOLD, spaceAfter=1)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2b', fontName=_HEAD_FONT, fontSize=11, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(HRFlowable(width="100%", thickness=3, color=NAVY, spaceAfter=6))
    elif _style_seed == 2:
        # Modern compact
        elements.append(HRFlowable(width="100%", thickness=2, color=GOLD, spaceAfter=2))
        elements.append(Paragraph(f"{_pm}  |  {_ralg}",
            ParagraphStyle('MH1c', fontName=_HEAD_FONT, fontSize=9, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(HRFlowable(width="100%", thickness=1, color=NAVY, spaceAfter=6))
    elif _style_seed == 3:
        # Navy bg with gold text
        elements.append(Spacer(1, 4))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1d', fontName=_HEAD_FONT, fontSize=13, alignment=1,
                           textColor=NAVY, spaceAfter=0, backColor=(colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#EDEDED')))))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2d', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=GOLD, spaceAfter=2)))
        elements.append(HRFlowable(width="40%", thickness=0.5, color=GOLD, spaceAfter=6))
    elif _style_seed == 4:
        # Gold underline style
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1e', fontName=_HEAD_FONT, fontSize=12, alignment=1,
                           textColor=NAVY, spaceAfter=1,
                           borderWidth=0, borderPadding=2)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2e', fontName=_HEAD_FONT, fontSize=9, alignment=1,
                           textColor=_muted, spaceAfter=4)))
    elif _style_seed == 5:
        # Kichwa kimepambwa kwa rangi ya accent — background bar
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1f', fontName=_HEAD_FONT, fontSize=14, alignment=1,                            textColor=_hdr_text, spaceAfter=1, backColor=(colors.white if handwritten and _HANDWRITING_AVAILABLE else NAVY),
                           borderPadding=3, borderWidth=0)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2f', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=GOLD, spaceAfter=2)))
        elements.append(HRFlowable(width="100%", thickness=1, color=NAVY, spaceAfter=6))
    elif _style_seed == 6:
        # Mbili juu-chini (PM kubwa, RALG chini yake kwa italiki)
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1g', fontName=_HEAD_FONT, fontSize=15, alignment=1,
                           textColor=NAVY, spaceAfter=0)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2g', fontName=_BODY_FONT, fontSize=10, alignment=1,
                           textColor=DARK_GOLD, spaceAfter=2)))
        elements.append(HRFlowable(width="70%", thickness=0.5, color=DARK_GOLD, spaceAfter=6))
    else:
        # Compact — PM na RALG kwa mstari mmoja, navy
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(f"{_pm}  •  {_ralg}",
            ParagraphStyle('MH1h', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=NAVY, spaceAfter=1)))
        elements.append(HRFlowable(width="60%", thickness=2, color=GOLD, spaceAfter=6))

    # ── Title ──
    elements.append(Paragraph(_sow_title,
        ParagraphStyle('ST', fontName=_HEAD_FONT, fontSize=18, alignment=1,
                       textColor=NAVY, spaceAfter=10)))

    # ── Cover info: styled table (bilingual labels) ──
    lbl = ParagraphStyle('lbl', fontName=_HEAD_FONT, fontSize=10, textColor=_hdr_text, leading=14)
    val = ParagraphStyle('val', fontName=_BODY_FONT, fontSize=10, textColor=_body_text, leading=14)
    def _pv(value, fallback=''):
        """Safe value for Paragraph — kamwe usipe None."""
        return str(value or fallback)

    info_rows = [
        [Paragraph(_tl("Teacher's Name", was_swahili), lbl), Paragraph(_pv(teacher_name), val)],
        [Paragraph(_tl('School Name', was_swahili), lbl), Paragraph(_pv(school_name, '____________________'), val)],
        [Paragraph(_tl('Subject', was_swahili), lbl), Paragraph(_pv(subject), val)],
        [Paragraph(_tl('Class', was_swahili), lbl), Paragraph(_pv(class_name), val)],
        [Paragraph(_tl('Term', was_swahili), lbl), Paragraph(_pv(term), val)],
        [Paragraph(_tl('Year', was_swahili), lbl), Paragraph(_pv(year), val)],
        [Paragraph(_tl('Total Weeks', was_swahili), lbl), Paragraph(_pv(total_weeks), val)],
        [Paragraph(_tl('Syllabus', was_swahili), lbl), Paragraph(_pv(syllabus), val)],
    ]
    info_table = Table(info_rows, colWidths=[180, 280])
    info_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), (colors.white if handwritten and _HANDWRITING_AVAILABLE else NAVY)),
        ('TEXTCOLOR', (0, 0), (0, -1), (_hdr_text if handwritten and _HANDWRITING_AVAILABLE else colors.white)),
        ('BACKGROUND', (1, 0), (1, -1), (colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#FFFFFF'))),
        ('ROWBACKGROUNDS', (1, 0), (1, -1), [(colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#FFFFFF')), STRIPE]),
        ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
        ('BOX', (0, 0), (-1, -1), 2, GOLD),
        ('LINEBELOW', (0, 0), (-1, 0), 1.2, GOLD),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
    ]))
    elements.append(info_table)
    # ── PageBreak: Cover page ends here, content starts on page 2 ──
    elements.append(PageBreak())

    if scheme_data and fmt == 'notable':
        # ══════════════════════════════════════════════════════════════════
        # BILA JEDWALI (E-Logbook / VETA) — numbered list, no table grid
        # ══════════════════════════════════════════════════════════════════
        _scheme_lbl = lambda en: (SWAHILI_SCHEME_KEYS.get(en, en) if was_swahili else en)
        _lb_head = ParagraphStyle('LbHead', fontName=_HEAD_FONT, fontSize=_fs + 1.5,
                                  leading=_fs + 5, textColor=NAVY, spaceBefore=10, spaceAfter=3)
        _lb_val = ParagraphStyle('LbVal', fontName=_BODY_FONT, fontSize=_fs,
                                 leading=_fs + 3.5, textColor=_body_text,
                                 leftIndent=14, spaceAfter=2.5)
        _field_order = ['Month', 'Week', 'Number of Periods', 'Main Competence', 'Specific Competences',
                        'Main Learning Activities', 'Specific Learning Activities',
                        'Teaching and Learning Methods', 'Teaching and Learning Resources',
                        'Assessment Tools', 'References', 'Remarks']
        for _n, _row in enumerate(scheme_data, start=1):
            _parts = []
            for _k in ('Month', 'Week', 'Number of Periods'):
                _vv = str(_row.get(_k, '') or '').strip()
                if _vv:
                    _parts.append(f"{_scheme_lbl(_k)}: {_vv}")
            elements.append(Paragraph(f"{_n}. {' | '.join(_parts) if _parts else _scheme_lbl('Main Competence')}", _lb_head))
            for _k in _field_order:
                _vv = str(_row.get(_k, '') or '').strip()
                if not _vv:
                    continue
                elements.append(Paragraph(f"<b>{_scheme_lbl(_k)}:</b> {_vv.replace('&', '&amp;').replace('<', '&lt;')}", _lb_val))
            elements.append(Spacer(1, 4))
    elif scheme_data:
        headers = list(scheme_data[0].keys())
        WIDTH_MAP = {
            'Main Competence': 76, 'Specific Competences': 76,
            'Main Learning Activities': 70, 'Specific Learning Activities': 78,
            'Month': 52, 'Week': 34, 'Number of Periods': 48,
            'Teaching and Learning Methods': 66,
            'Teaching and Learning Resources': 66,
            'Assessment Tools': 56, 'References': 66, 'Remarks': 70,
        }
        TOTAL = 806
        col_widths = []
        center_cols = set()
        for i, h in enumerate(headers):
            w = WIDTH_MAP.get(h)
            if w is None:
                for k, v in WIDTH_MAP.items():
                    if k.lower() in h.lower() or h.lower() in k.lower():
                        w = v
                        break
            col_widths.append(w if w else max(30, TOTAL // max(1, len(headers))))
            hl = h.lower()
            if 'month' in hl or 'week' in hl or 'period' in hl:
                center_cols.add(i)
        scale = TOTAL / max(1, sum(col_widths))
        col_widths = [w * scale for w in col_widths]

        _cell_center = ParagraphStyle('SchCellC', parent=cell_style, alignment=1)
        table_data = [[Paragraph(h, hdr_style) for h in headers]]
        for row in scheme_data:
            cells = []
            for i, h in enumerate(headers):
                _st = _cell_center if i in center_cols else cell_style
                cells.append(Paragraph(str(row.get(h, '') or ''), _st))
            table_data.append(cells)

        tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
        ts = [
            ('BACKGROUND', (0, 0), (-1, 0), _hdr_bg),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 0.35, BORDER),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('LINEBELOW', (0, 0), (-1, 0), 1.2, GOLD),
        ]
        for i in range(1, len(table_data)):
            bg = STRIPE if i % 2 == 0 else colors.white
            ts.append(('BACKGROUND', (0, i), (-1, i), bg))
        tbl.setStyle(TableStyle(ts))
        elements.append(tbl)

    if handwritten and _HANDWRITING_AVAILABLE:
        _hw_vary_elements(elements, teacher)
    _build_with_page_numbers(doc, elements, _scheme_cover, _scheme_header)
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="Scheme_of_Work_{subject}_{class_name}.pdf"'
    return response


def download_scheme_word(request):
    """Export Scheme of Work as Word (.docx)."""
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)

    from docx import Document
    from docx.shared import Pt, RGBColor, Cm
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    data = json.loads(request.body)
    scheme_data = data.get('scheme_data', [])
    subject = data.get('subject', '')
    class_name = data.get('class_name', '')
    term = data.get('term', '')
    year = data.get('year', '')
    teacher_name = data.get('teacher_name', '')
    school_name = data.get('school_name', '')
    # ── Muundo / Format: 'table' (jedwali) au 'notable' (bila jedwali — VETA) ──
    fmt = str(data.get('format', 'table')).lower()
    if fmt not in ('table', 'notable'):
        fmt = 'table'

    # Normalize Swahili keys to English for Word processing
    was_swahili = _has_swahili_keys(scheme_data)
    if was_swahili:
        scheme_data = _normalize_scheme_keys(scheme_data)

    doc = Document()
    # Kiswahili Azimio la Kazi title
    if was_swahili:
        doc.core_properties.title = f"AZIMIO LA KAZI — {subject}"
        title = doc.add_heading(f"AZIMIO LA SOMO LA {subject.upper()} — MUHULA WA {term} {year}", level=1)
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        info = doc.add_paragraph(f"JINA LA MWALIMU: {teacher_name}    SHULE: {school_name}    DARASA: {class_name}")
        info.alignment = WD_ALIGN_PARAGRAPH.CENTER
    else:
        doc.core_properties.title = f"Scheme of Work — {subject}"
        title = doc.add_heading(f"{subject} — {class_name} — Term {term} {year}", level=1)
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        info = doc.add_paragraph(f"Teacher: {teacher_name}    School: {school_name}")
    info.alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph()

    if scheme_data and fmt == 'notable':
        # ══════════════════════════════════════════════════════════════════
        # BILA JEDWALI (E-Logbook / VETA) — numbered list, no table grid
        # ══════════════════════════════════════════════════════════════════
        section = doc.sections[0]
        section.page_width = Cm(21.0)
        section.page_height = Cm(29.7)
        section.left_margin = section.right_margin = Cm(1.8)
        section.top_margin = section.bottom_margin = Cm(1.8)
        _field_order = ['Month', 'Week', 'Number of Periods', 'Main Competence', 'Specific Competences',
                        'Main Learning Activities', 'Specific Learning Activities',
                        'Teaching and Learning Methods', 'Teaching and Learning Resources',
                        'Assessment Tools', 'References', 'Remarks']
        for _i, _row in enumerate(scheme_data, start=1):
            _parts = []
            for _k in ('Month', 'Week', 'Number of Periods'):
                _vv = str(_row.get(_k, '') or '').strip()
                if _vv:
                    _lbl = SWAHILI_SCHEME_KEYS.get(_k, _k) if was_swahili else _k
                    _parts.append(f"{_lbl}: {_vv}")
            _h = doc.add_paragraph()
            _hr = _h.add_run(f"{_i}. {' | '.join(_parts)}")
            _hr.bold = True
            _hr.font.size = Pt(11)
            _hr.font.color.rgb = RGBColor(0x0A, 0x2B, 0x5E)
            for _k in _field_order:
                _vv = str(_row.get(_k, '') or '').strip()
                if not _vv:
                    continue
                _lbl = SWAHILI_SCHEME_KEYS.get(_k, _k) if was_swahili else _k
                _p = doc.add_paragraph()
                _p.paragraph_format.left_indent = Cm(0.6)
                _p.paragraph_format.space_after = Pt(2)
                _r1 = _p.add_run(f"{_lbl}: ")
                _r1.bold = True
                _r1.font.size = Pt(10)
                _r2 = _p.add_run(_vv)
                _r2.font.size = Pt(10)
            doc.add_paragraph()
    elif scheme_data:
        headers = list(scheme_data[0].keys())
        table = doc.add_table(rows=1, cols=len(headers))
        table.style = 'Table Grid'

        WIDTH_CM = {
            'Main Competence': 2.6, 'Specific Competences': 2.6,
            'Main Learning Activities': 2.4, 'Specific Learning Activities': 2.8,
            'Month': 1.3, 'Week': 1.2, 'Number of Periods': 1.1,
            'Teaching and Learning Methods': 2.2,
            'Teaching and Learning Resources': 2.2,
            'Assessment Tools': 1.9, 'References': 2.2, 'Remarks': 2.5,
        }
        TOTAL_CM = 24.0
        col_cms = []
        for h in headers:
            w = WIDTH_CM.get(h)
            if w is None:
                for k, v in WIDTH_CM.items():
                    if k.lower() in h.lower() or h.lower() in k.lower():
                        w = v
                        break
            col_cms.append(w if w else TOTAL_CM / len(headers))
        scale_cm = TOTAL_CM / sum(col_cms)
        col_cms = [w * scale_cm for w in col_cms]

        section = doc.sections[0]
        section.page_width = Cm(29.7)
        section.page_height = Cm(21.0)
        section.left_margin = section.right_margin = Cm(1.2)
        section.top_margin = section.bottom_margin = Cm(1.2)

        hdr_cells = table.rows[0].cells
        for i, h in enumerate(headers):
            hdr_cells[i].text = h
            hdr_cells[i].width = Cm(col_cms[i])
            p = hdr_cells[i].paragraphs[0]
            if p.runs:
                p.runs[0].bold = True
                p.runs[0].font.size = Pt(8)
                p.runs[0].font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            tc = hdr_cells[i]._tc
            tcPr = tc.get_or_add_tcPr()
            shd = OxmlElement('w:shd')
            shd.set(qn('w:val'), 'clear')
            shd.set(qn('w:color'), 'auto')
            shd.set(qn('w:fill'), '0A2B5E')
            tcPr.append(shd)

        for ri, row in enumerate(scheme_data):
            row_cells = table.add_row().cells
            fill_hex = 'EBF0FB' if ri % 2 == 0 else 'FFFFFF'
            for i, h in enumerate(headers):
                row_cells[i].width = Cm(col_cms[i])
                row_cells[i].text = str(row.get(h, '') or '')
                p = row_cells[i].paragraphs[0]
                if p.runs:
                    p.runs[0].font.size = Pt(8)
                tc = row_cells[i]._tc
                tcPr = tc.get_or_add_tcPr()
                shd = OxmlElement('w:shd')
                shd.set(qn('w:val'), 'clear')
                shd.set(qn('w:color'), 'auto')
                shd.set(qn('w:fill'), fill_hex)
                tcPr.append(shd)

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    safe_name = f"Scheme_{subject}_{class_name}".replace(' ', '_')
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.docx"'
    return response


def ajax_load_saved_scheme(request):
    """Load most recent saved SchemeOfWork from DB (works for both Django users & TLM teachers)."""
    try:
        tlm_teacher = get_tlm_teacher(request)
        scheme = None
        if request.user.is_authenticated and _is_curriculum_user(request.user):
            try:
                student = StudentTeacher.objects.get(user=request.user)
                scheme = (SchemeOfWork.objects
                          .filter(student=student)
                          .select_related('subject')
                          .order_by('-updated_at')
                          .first())
            except StudentTeacher.DoesNotExist:
                pass
        if not scheme and tlm_teacher and tlm_teacher.school:
            # TLM teacher: load by school and teacher_name
            scheme = (SchemeOfWork.objects
                      .filter(school=tlm_teacher.school, teacher_name=tlm_teacher.full_name)
                      .select_related('subject')
                      .order_by('-updated_at')
                      .first())
        if not scheme or not scheme.scheme_data:
            return JsonResponse({'success': False, 'error': 'Hakuna mpango uliohifadhiwa. Tengeneza kwanza.'}, status=404)
        return JsonResponse({
            'success': True,
            'data': scheme.scheme_data,
            'saved_id': scheme.id,
            'meta': {
                'subject': scheme.subject.name,
                'class_name': scheme.class_name,
                'term': scheme.term,
                'year': scheme.year,
                'teacher_name': scheme.teacher_name,
                'school_name': scheme.school.name if scheme.school else '',
                'total_weeks': scheme.total_weeks,
                'syllabus': scheme.syllabus,
                'format': scheme.format,
                'updated_at': scheme.updated_at.strftime('%d %b %Y, %H:%M'),
            }
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': 'Hitilafu: ' + str(e)[:100]}, status=500)


def ajax_load_scheme_by_id(request, scheme_id):
    """Load a specific SchemeOfWork by ID for viewing/editing from the library."""
    try:
        scheme = SchemeOfWork.objects.select_related('subject', 'school').get(id=scheme_id)
        if not scheme.scheme_data:
            return JsonResponse({'success': False, 'error': 'Scheme haina data.'}, status=404)
        return JsonResponse({
            'success': True,
            'data': scheme.scheme_data,
            'saved_id': scheme.id,
            'meta': {
                'subject': scheme.subject.name if scheme.subject else '',
                'class_name': scheme.class_name,
                'term': scheme.term,
                'year': scheme.year,
                'teacher_name': scheme.teacher_name or '',
                'school_name': scheme.school.name if scheme.school else '',
                'total_weeks': scheme.total_weeks,
                'syllabus': scheme.syllabus,
                'format': scheme.format,
                'updated_at': scheme.updated_at.strftime('%d %b %Y, %H:%M'),
            }
        })
    except SchemeOfWork.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Scheme haipatikani.'}, status=404)


# =============================================================================
# LESSON PLAN
# =============================================================================

# =============================================================================
# E-LOGBOOK (BILA JEDWALI) LESSON PLAN — VETA format
# =============================================================================

def _notable_lp_prompt(**kw):
    """AI prompt kwa LESSON PLAN ya E-Logbook (bila jedwali) — format inayotumiwa
    na walimu wa VETA (Mpangilio wa kazi wa E-Logbook)."""
    return f"""Generate a LESSON PLAN using the VETA E-LOGBOOK format (type against each item — NO tables, NO IDDR grid).

============================================
LESSON PLAN
(Format to be used in E-Logbook. Type against each item)
============================================

Teacher's Name: {kw.get('teacher_name') or '...............................'}
Subject Name: {kw.get('subject') or ''}
Date: {datetime.now().strftime("%d/%m/%Y")}
Class/Stream: {kw.get('full_class') or kw.get('class_name') or ''}
Period: {kw.get('period') or '...............................'}
Time: {kw.get('time') or '...............................'}
Number of students Registered in the Class: Male: {kw.get('total_boys') or '......'}  Female: {kw.get('total_girls') or '......'}  Total: {kw.get('total_students') or '......'}
Number of students Present in the Class: Male: {kw.get('present_boys') or '......'}  Female: {kw.get('present_girls') or '......'}  Total: {kw.get('present_students') or '......'}

Education level: {kw.get('education_level')} | Term: {kw.get('term')} | Year: {kw.get('year')} | Duration: {kw.get('duration')} minutes

{kw.get('lp_language_instruction') or ''}

{kw.get('ref_block') or ''}-- CONTENT MATCHING (CRITICAL) --
ALL content below MUST be specifically about:
   - Subject: {kw.get('subject')}
   - Class: {kw.get('full_class') or kw.get('class_name')}
   - Main Topic: \"{kw.get('topic')}\"
   - Sub-Topic: \"{kw.get('subtopic') or 'N/A'}\"

-- THE 6 NUMBERED ITEMS --
1. Main Topic: {kw.get('topic')}
   Sub-Topic: {kw.get('subtopic') or 'N/A'}
2. Competences: REAL numbered competence(s) (e.g. \"1.0 Topic Name\") kutoka mtaala wa {kw.get('subject')} kwa darasa hili — specific kwa mada hii.
3. Main Objectives: Lengthy overall objective for the lesson (what the teacher aims to achieve).
   Specific Objectives: 2-3 measurable objectives, each starting with a verb (define, explain, apply, demonstrate, construct, test...) — specific to \"{kw.get('topic')}\" / \"{kw.get('subtopic') or 'N/A'}\".
4. Teaching Methods/Strategies: real CBC methods (e.g. Demonstration, Group Discussion, Practical Work, Question & Answer, Discovery, Role Play, Project-based) — specific for this practical/technical topic.
5. Teaching and Learning Materials/Aids: specific real materials for THIS topic (e.g. tools, apparatus, charts, specimens, PPE, TIE textbook pages) — NOT generic.
6. References: LATEST TIE / VETA-NACTE reference: \"Tanzania Institute of Education. (2024). {kw.get('subject')}. Tanzania Institute of Education.\" (+ any practical manual).

Remarks: short paragraph evaluating student achievement, challenges, and way forward.

Output ONLY valid JSON with EXACTLY this structure (no extra text, no markdown):
{{
    "competences": "...",
    "main_objectives": "...",
    "specific_objectives": "1. ...\n2. ...\n3. ...",
    "teaching_methods": "...",
    "teaching_resources": "...",
    "references": "...",
    "remarks": "..."
}}

⚠️ LANGUAGE REMINDER: ALL text values MUST be in the language specified by the LANGUAGE instruction above. Return ONLY the JSON object."""


def _normalize_notable_lp(raw, topic='', subtopic='', subject=''):
    """Normalize AI output ya E-Logbook format kuwa lesson_data yenye keys zote
    (zile za E-Logbook + zile za kuhifadhi DB). Inatumika pia kama fallback."""
    if not raw or not isinstance(raw, dict):
        raw = {}

    def _g(*keys):
        for k in keys:
            if raw.get(k):
                return raw.get(k)
        return ''

    comp = str(_g('competences', 'main_competence')).strip() or f"1.0 {topic} — Demonstrate understanding of {topic}"
    main_obj = str(_g('main_objectives', 'specific_competence')).strip() or f"By the end of this lesson, the teacher aims to enable students to master {topic} ({subtopic or 'the subtopic'})."
    spec_obj = str(_g('specific_objectives', 'specific_activity')).strip() or f"By the end of this lesson, students should be able to:\n- Define {topic}\n- Explain key concepts of {topic}\n- Apply {topic} in real-life/practical situations"
    methods = str(_g('teaching_methods')).strip() or "Demonstration, Group Discussion, Practical Work, Question and Answer"
    resources = str(_g('teaching_resources')).strip() or "TIE textbook, Chalkboard, Charts, Tools and apparatus, PPE"
    refs = str(_g('references')).strip() or f"Tanzania Institute of Education. (2024). {subject}. Tanzania Institute of Education."
    remarks = str(_g('remarks')).strip() or "Students participated well. Some need more practice — remedial work will be given next lesson."

    spec_obj_lines = [s.strip() for s in re.split(r'[\n\r]+', spec_obj) if s.strip()]

    return {
        'format': 'notable',
        'competences': comp,
        'main_objectives': main_obj,
        'specific_objectives': spec_obj,
        'teaching_methods': methods,
        # legacy keys (display + DB)
        'main_competence': comp,
        'specific_competence': main_obj,
        'main_activity': main_obj,
        'specific_activity': spec_obj,
        'previous_knowledge': spec_obj,
        'learning_objectives': spec_obj_lines or [main_obj],
        'teaching_resources': resources,
        'references': refs,
        'remarks': remarks,
        'lesson_development': [],
        'student_statistics': raw.get('student_statistics', {}),
    }


def lesson_plan_view(request):
    """Display lesson plan generator form — requires TLM registration."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:lesson_plan')}")
    
    education_levels = _cached_education_levels()

    import json as _json
    classes_by_level = _cached_level_classes()

    # Filter subjects by education level (Primary → primary, Advanced → advanced, Ordinary → secondary)
    subjects_by_level = {
        lvl.id: _subjects_for_level(lvl.name)
        for lvl in education_levels
    }
    student = None
    school = None
    if request.user.is_authenticated and _is_curriculum_user(request.user):
        try:
            student = StudentTeacher.objects.select_related('selected_school').get(user=request.user)
            school = student.selected_school
            if not school:
                app = StudentApplication.objects.filter(student=student, status='approved').select_related('school').first()
                if app:
                    school = app.school
        except StudentTeacher.DoesNotExist:
            pass

    # Get teacher info for auto-fill
    teacher_name = teacher.full_name if teacher else ''
    teacher_school_name = teacher.school.name if teacher and teacher.school else ''
    teacher_school_level = teacher.school.level if teacher and teacher.school else ''
    teacher_subject_id = teacher.subject.id if teacher and teacher.subject else ''
    teacher_subject_name = teacher.subject.name if teacher and teacher.subject else ''
    teacher_subject_level = teacher.subject.level if teacher and teacher.subject else ''
    teacher_class_name = teacher.class_name if teacher else ''
    teacher_stream = teacher.stream if teacher else ''
    teacher_total_boys = teacher.total_boys if teacher else 0
    teacher_total_girls = teacher.total_girls if teacher else 0

    # ── Lesson plans generated by this teacher (today) ──
    _now = timezone.now()
    _today = _now.date()

    if teacher and teacher.school:
        _my_lessons = LessonPlan.objects.filter(
            teacher_name=teacher.full_name,
            school=teacher.school,
        )
        lesson_plans_today = _my_lessons.filter(created_at__date=_today).count()
        # Lesson plans generated TODAY (for the 'Imetengenezwa Leo' section)
        todays_lesson_plans = list(
            _my_lessons.filter(created_at__date=_today)
            .select_related('subject')
            .order_by('-created_at')[:6]
        )
        # Most recent plans (fallback display + 'Load Saved' quick list)
        recent_lesson_plans = list(
            _my_lessons.select_related('subject')
            .order_by('-created_at')[:6]
        )
    else:
        lesson_plans_today = 0
        todays_lesson_plans = []
        recent_lesson_plans = []

    return render(request, 'curriculum/lesson_plan.html', {
        'lesson_plans_today': lesson_plans_today,
        'todays_lesson_plans': todays_lesson_plans,
        'recent_lesson_plans': recent_lesson_plans,
        'today': _today,
        'education_levels': education_levels,
        'classes_by_level_json': _json.dumps(classes_by_level),
        'subjects_by_level_json': _json.dumps(subjects_by_level),
        'student': student,
        'school': school,
        'teacher': teacher,
        'teacher_name': teacher_name,
        'teacher_school_name': teacher_school_name,
        'teacher_school_level': teacher_school_level,
        'teacher_subject_id': teacher_subject_id,
        'teacher_subject_name': teacher_subject_name,
        'teacher_subject_level': teacher_subject_level,
        'teacher_class_name': teacher_class_name,
        'teacher_stream': teacher_stream,
        'teacher_total_boys': teacher_total_boys,
        'teacher_total_girls': teacher_total_girls,
    })


@csrf_exempt
def ajax_generate_lessonplan(request):
    """Generate lesson plan using AI — follows Tanzanian Teacher's Lesson Plan format."""
    if client is None:
        return JsonResponse({'success': False, 'error': 'Huduma ya AI haitumiki.'}, status=503)

    if request.method != 'POST':
        return JsonResponse({'success': False}, status=400)

    try:
        data = json.loads(request.body)

        education_level = data.get('education_level', '')
        class_name = data.get('class_name', '')
        stream = data.get('stream', '')
        subject = data.get('subject', '')
        subject_id = data.get('subject_id', '')
        topic = data.get('topic', '')
        subtopic = data.get('subtopic', '')
        term = data.get('term', 'I')
        year = data.get('year', 2026)
        duration = int(data.get('duration', 40))
        total_boys = data.get('total_boys', '')
        total_girls = data.get('total_girls', '')
        total_students = data.get('total_students', '')
        present_boys = data.get('present_boys', '')
        present_girls = data.get('present_girls', '')
        present_students = data.get('present_students', '')
        teacher_name = data.get('teacher_name', '')
        school_name = data.get('school_name', '')
        force_regenerate = bool(data.get('force_regenerate', False))

        # ── Reuse cached lesson plan (instant) unless force_regenerate ──
        if not force_regenerate:
            try:
                import hashlib as _hl
                _cache_key = 'lp:' + _hl.md5(json.dumps({
                    'el': education_level, 'cls': class_name, 'str': stream,
                    'subj': subject, 'top': topic, 'sub': subtopic,
                    'term': term, 'yr': year, 'dur': duration, 'fmt': data.get('format', 'table'),
                    'lang': data.get('language', ''),
                }, sort_keys=True).encode()).hexdigest()
                _cached = cache.get(_cache_key)
                if _cached and isinstance(_cached, dict) and _cached.get('data'):
                    return JsonResponse({'success': True, 'data': _cached['data'], 'saved_id': _cached.get('saved_id'), 'cached': True})
            except Exception as _ce:
                logger.warning(f"[Lesson] cache lookup failed: {_ce}")

        full_class = f"{class_name}{stream}" if stream else class_name

        # Calculate IDDR time allocation (15% / 40% / 30% / 15%)
        # Jumla LAZIMA iwe sawa na muda wa kipindi (duration). Zamani max()
        # ilifanya vipindi vifupi (mf. dakika 15) vitoe jumla ya dakika 28.
        intro_time = max(1, round(duration * 0.15))
        dev_time = max(1, round(duration * 0.40))
        design_time = max(1, round(duration * 0.30))
        real_time = max(0, duration - intro_time - dev_time - design_time)

        # ── Language: manual selection (english/kiswahili) or auto-detect ──
        _lp_tlm = get_tlm_teacher(request)
        _lp_language = data.get('language', getattr(_lp_tlm, 'preferred_language', 'auto') if _lp_tlm else 'auto')
        _lp_school_level = _lp_tlm.school.level if _lp_tlm and _lp_tlm.school else ''
        lp_language_instruction = _get_lp_language_instruction(_lp_language, subject, _lp_school_level)

        # ── Adopt text from reference PDF (kitabu) ──
        _lp_ref_title, _lp_ref_text = '', ''
        try:
            _lp_lvl_code = (education_level or '').strip().lower()
            if 'primary' in _lp_lvl_code:
                _lp_lvl_code = 'primary'
            elif 'advanced' in _lp_lvl_code:
                _lp_lvl_code = 'advanced'
            elif 'technical' in _lp_lvl_code or 'veta' in _lp_lvl_code:
                _lp_lvl_code = 'technical'
            else:
                _lp_lvl_code = 'ordinary'
            _lp_ref_title, _lp_ref_text = _gather_reference_text(subject, class_name, _lp_lvl_code, topic, subtopic)
        except Exception as _re:
            logger.warning(f"[Lesson] ref gather failed: {_re}")
        ref_block_lp = ''
        if _lp_ref_text:
            ref_block_lp = (f"SOURCE MATERIAL — EXCERPT FROM \"{_lp_ref_title}\" (kitabu/notes halisi):\n"
                            f"<excerpt>\n{_lp_ref_text}\n</excerpt>\n"
                            "Use this source as your PRIMARY teaching reference: follow its syllabus coverage, "
                            "definitions, notation and worked examples for this topic. Rewrite in your own "
                            "teacher voice — do NOT copy passages word-for-word, but ADOPT the content, "
                            "topics and examples.\n\n")
            # Prepend to language instruction so the inline prompt adopts it too
            lp_language_instruction = ref_block_lp + lp_language_instruction

        # ── Muundo / Format: 'table' (IDDR) au 'notable' (E-Logbook bila jedwali) ──
        fmt = (data.get('format') or 'table').lower()
        period = data.get('period', '')
        period_time = data.get('time', '')

        if fmt == 'notable':
            prompt = _notable_lp_prompt(
                teacher_name=teacher_name, school_name=school_name, subject=subject,
                full_class=full_class, class_name=class_name, education_level=education_level,
                term=term, year=year, duration=duration, topic=topic, subtopic=subtopic,
                total_boys=total_boys, total_girls=total_girls, total_students=total_students,
                present_boys=present_boys, present_girls=present_girls, present_students=present_students,
                period=period, time=period_time, lp_language_instruction=lp_language_instruction,
                ref_block=ref_block_lp,
            )
        else:
            fmt = 'table'
            prompt = f"""Generate a TEACHER'S LESSON PLAN for a Tanzanian {education_level} classroom following the OFFICIAL TAMISEMI (PRIME MINISTER'S OFFICE - REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT) format.

============================================
PRIME MINISTER'S OFFICE
REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT
TEACHER'S LESSON PLAN
============================================

School: {school_name or '[School Name]'}
Teacher's Name: {teacher_name}
Subject: {subject}
Form/Class: {full_class}
Date: {datetime.now().strftime("%d/%m/%Y")}

Main Topic: {topic}
Sub-topic: {subtopic or 'N/A'}

Main Competence: Numbered format "1.0 Topic Name" - the REAL numbered competence from the Tanzanian syllabus for this subject/class.
Specific Competence: The REAL specific competence from the syllabus for this subtopic.

Term: {term}, Year: {year}
Duration: {duration} minutes

{lp_language_instruction}

-- STUDENT STATISTICS --
Registered Boys: {total_boys or 'N/A'}, Registered Girls: {total_girls or 'N/A'}, Total: {total_students or 'N/A'}
Present Boys: {present_boys or 'N/A'}, Present Girls: {present_girls or 'N/A'}, Present Total: {present_students or 'N/A'}

-- TEACHING PROCESS (IDDR Model) --

CRITICAL REQUIREMENTS - MUST FOLLOW EXACTLY:

!!! CONTENT MATCHING (CRITICAL): ALL content below MUST be specifically about:
   - Subject: {subject} (do NOT use a different subject)
   - Class: {full_class} (do NOT use a different form level)
   - Main Topic: "{topic}" (ALL content must relate DIRECTLY to this topic)
   - Sub-topic: "{subtopic or 'N/A'}" (ALL content must relate DIRECTLY to this subtopic)
   FAILURE: If you use content for a different topic, subject, or class, the output is WRONG.

1. main_competence: Use numbered format like "1.0 Topic Name" - the REAL Tanzanian syllabus competence for {subject} {full_class}
2. specific_competence: REAL subtopic-specific competence from the {subject} syllabus for this subtopic
3. specific_activity: Start with "By the end of this lesson, students should be able to:" then list 2-3 measurable outcomes SPECIFIC to "{topic}" and "{subtopic}"
4. references: Use the LATEST TIE textbook format - "Tanzania Institute of Education. (2024). {subject} for Secondary Schools Student's Book. Tanzania Institute of Education." If primary: "Tanzania Institute of Education. (2024). {subject} for Primary Schools Pupil's Book. Tanzania Institute of Education."
5. teaching_resources: MUST include specific, real resources for THIS topic (not generic) - e.g. TIE textbook pages, charts, real specimens, manila sheets, markers
6. remarks: Must be a detailed paragraph evaluating student achievement, specific challenges faced, and concrete way forward
7. student_statistics: Provide registered/present counts for girls and boys

!!! ALL lesson_development stages MUST use the EXACT topic "{topic}" and subtopic "{subtopic}":
   - Introduction: relate directly to "{topic}"
   - Competence Development: explore "{topic}" / "{subtopic}" specifically
   - Design: apply "{topic}" in real-life contexts
   - Realisation: assess understanding of "{topic}" / "{subtopic}"

Lesson Development uses the IDDR Model with these 5 columns per stage: stage, time, teaching_activities, learning_activities, assessment_criteria. Each stage MUST have detailed, Tanzania-specific content using CBC methodologies.

Output ONLY valid JSON with this EXACT structure.
⚠️ LANGUAGE REMINDER: ALL text values MUST be in the language specified by the LANGUAGE instruction above. If Kiswahili -> ALL values KISWAHILI. If English -> ALL values ENGLISH. CHECK every field before outputting!
{{
    "main_competence": "1.0 [Competence description in the language specified above]",
    "specific_competence": "[Specific competence in the language specified above]",
    "main_activity": "[Main learning activity in the language specified above]",
    "specific_activity": "[Specific learning activity in the language specified above]",
    "teaching_resources": "[Teaching resources in the language specified above]",
    "references": "[References in the language specified above]",
    "student_statistics": {{"registered_girls": "", "registered_boys": "", "present_girls": "", "present_boys": ""}},
    "lesson_development": [
        {{"stage": "[Stage 1 name in the language specified]", "time": "{intro_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 2 name in the language specified]", "time": "{dev_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 3 name in the language specified]", "time": "{design_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 4 name in the language specified]", "time": "{real_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}}
    ],
    "remarks": "[Remarks in the language specified above]"
}}

All text values must be plain strings. Use REAL Tanzanian content. Return ONLY the JSON object, no extra text."""

        response = client.models.generate_content(model=model_name, contents=prompt)
        response_text = response.text

        cleaned = re.sub(r'```json\s*', '', response_text)
        cleaned = re.sub(r'```\s*', '', cleaned).strip()

        start_idx = cleaned.find('{')
        end_idx = cleaned.rfind('}')
        if start_idx != -1 and end_idx != -1:
            json_str = cleaned[start_idx:end_idx + 1]
            try:
                lesson_data = json.loads(json_str)
            except json.JSONDecodeError:
                logger.warning(f"[Lesson] JSON parse error - sanitizing control chars...")
                try:
                    lesson_data = json.loads(_sanitize_json_control_chars(json_str))
                except json.JSONDecodeError:
                    lesson_data = None
        else:
            lesson_data = None
        
        if lesson_data is None:
            # Could not parse JSON, use fallback default data
            # Fallback: generate sensible defaults
            lesson_data = {
                "main_competence": f"1.0 {topic} - Demonstrate understanding of {topic}",
                "specific_competence": f"Explain key concepts of {topic} based on the Tanzanian syllabus",
                "main_activity": f"Within 1 period students should be able to describe and apply {topic}",
                "specific_activity": f"By the end of this lesson, students should be able to:\n- Define {topic}\n- Explain key concepts of {topic}\n- Apply {topic} in real-life situations",
                "teaching_resources": "TIE textbook, Chalkboard/Whiteboard, Charts, Real objects, Manila sheets, Markers",
                "references": f"Tanzania Institute of Education. (2024). {subject} for Secondary Schools Student's Book. Tanzania Institute of Education.",
                "lesson_development": [
                    {"stage": "Introduction", "time": f"{intro_time:02d}", "teaching_activities": f"Display pictures/video about {topic}. Ask students questions to activate prior knowledge.", "learning_activities": "Observe pictures and respond to questions.", "assessment_criteria": "Questions about the lesson are answered."},
                    {"stage": "Competence Development", "time": f"{dev_time:02d}", "teaching_activities": f"Guide students in groups to explore {topic}. Provide guiding questions and resources.", "learning_activities": "Discuss in groups and share findings.", "assessment_criteria": "Concepts taught are clearly explained."},
                    {"stage": "Design", "time": f"{design_time:02d}", "teaching_activities": f"Ask students to apply knowledge of {topic} in real-life contexts through exercises.", "learning_activities": "Complete exercises and present findings.", "assessment_criteria": "Correct application of concepts."},
                    {"stage": "Realisation", "time": f"{real_time:02d}", "teaching_activities": "Assess student understanding through oral questions or short quiz. Provide feedback.", "learning_activities": "Respond to assessment questions and reflect.", "assessment_criteria": "Achievement of lesson objectives."}
                ],
                "student_statistics": {"registered_girls": "", "registered_boys": "", "present_girls": "", "present_boys": ""},
                "remarks": f"The students were able to explain {topic} due to the use of interactive teaching and learning methods. However, some students need more clarification. I will address this in the next lesson through remedial activities."
            }

        # ── E-Logbook (bila jedwali): normalize keys za display + DB ──
        if fmt == 'notable':
            lesson_data = _normalize_notable_lp(lesson_data, topic=topic, subtopic=subtopic, subject=subject)

        saved_id = None
        try:
            tlm_teacher = get_tlm_teacher(request)
            student = None
            school = None
            if request.user.is_authenticated and _is_curriculum_user(request.user):
                try:
                    student = StudentTeacher.objects.get(user=request.user)
                    school = student.selected_school
                except StudentTeacher.DoesNotExist:
                    pass
            elif tlm_teacher and tlm_teacher.school:
                school = tlm_teacher.school
            
            if school:
                level_map = {'primary school': 'primary', 'ordinary level': 'ordinary', 'advanced level': 'advanced', 'technical / veta': 'technical', 'technical': 'technical'}
                edu_level = level_map.get((education_level or '').lower(), 'ordinary')
                subj_obj = None
                if subject_id:
                    try:
                        subj_obj = Subject.objects.get(id=int(subject_id))
                    except (Subject.DoesNotExist, ValueError):
                        pass
                if not subj_obj and subject:
                    subj_obj = Subject.objects.filter(name__iexact=subject).first()
                if subj_obj:
                    # Build lesson_development for DB (map new keys to old keys)
                    lp_development = []
                    for stage in lesson_data.get('lesson_development', []):
                        lp_development.append({
                            'stage': stage.get('stage', ''),
                            'time': stage.get('time', '') + ' min',
                            'teacher_activities': stage.get('teaching_activities', ''),
                            'student_activities': stage.get('learning_activities', ''),
                            'assessment_criteria': stage.get('assessment_criteria', ''),
                        })
                    lp_obj = LessonPlan.objects.create(
                        student=student, school=school, subject=subj_obj,
                        education_level=edu_level, class_name=class_name,
                        term=term, year=int(year), topic=topic, subtopic=subtopic or '',
                        date=timezone.now().date(), duration=duration,
                        total_boys=int(total_boys) if total_boys else 0,
                        total_girls=int(total_girls) if total_girls else 0,
                        total_students=int(total_students) if total_students else 0,
                        present_boys=int(present_boys) if present_boys else 0,
                        present_girls=int(present_girls) if present_girls else 0,
                        present_students=int(present_students) if present_students else 0,
                        teacher_name=teacher_name or (student.full_name if student else ''),
                        main_competence=lesson_data.get('main_competence', ''),
                        specific_competence=lesson_data.get('specific_competence', ''),
                        previous_knowledge=lesson_data.get('specific_activity', ''),
                        learning_objectives=lesson_data.get('learning_objectives') or [lesson_data.get('specific_activity', '')],
                        teaching_methods=[m for m in str(lesson_data.get('teaching_methods', '')).split(',') if m.strip()] if fmt == 'notable' else [],
                        teaching_resources=[lesson_data.get('teaching_resources', '')],
                        lesson_development=lp_development,
                        remarks=lesson_data.get('remarks', ''),
                        format=fmt,
                        generated_by_ai=True,
                    )
                    saved_id = lp_obj.id
                    cache.delete('curriculum_landing_stats')
        except Exception as save_err:
            logger.warning(f"[Curriculum] LessonPlan save error: {save_err}")

        # ── Cache the result for instant reuse ──
        try:
            import hashlib as _hl
            _cache_key = 'lp:' + _hl.md5(json.dumps({
                'el': education_level, 'cls': class_name, 'str': stream,
                'subj': subject, 'top': topic, 'sub': subtopic,
                'term': term, 'yr': year, 'dur': duration, 'fmt': data.get('format', 'table'),
                'lang': data.get('language', ''),
            }, sort_keys=True).encode()).hexdigest()
            cache.set(_cache_key, {'data': lesson_data, 'saved_id': saved_id}, 60 * 60 * 24 * 7)
        except Exception:
            pass
        return JsonResponse({'success': True, 'data': lesson_data, 'saved_id': saved_id})

    except Exception as e:
        import traceback
        traceback.print_exc()
        raw = str(e)
        logger.error(f"[Lesson Gen Error] {type(e).__name__}: {raw[:300]}")
        if '413' in raw or 'request too large' in raw.lower():
            msg = f"Ombi ni kubwa mno kwa AI. Jaribu kupunguza maelezo au kubadili somo. Hitilafu: {raw[:200]}"
        elif 'quota' in raw.lower() or '429' in raw or 'rate' in raw.lower():
            msg = f"Kikomo cha matumizi: {raw[:200]}"
        else:
            msg = f"Hitilafu ya AI: {raw[:200]}"
        return JsonResponse({'success': False, 'error': msg}, status=500)


def _fill_iddr_times(ld, duration):
    """Hakikisha kila hatua ya IDDR ina dakika, na jumla = muda wa somo.

    AI mara nyingine hairudishi `time`; zamani safu ya Muda ilikuwa tupu na
    dakika hazikuwa zikijumlishwa kwa muda wa kipindi. Hapa tunajaza
    dakika kwa mgawanyo 15% / 40% / 30% / 15% wa `duration`.
    """
    try:
        duration = int(float(duration or 40))
    except (TypeError, ValueError):
        duration = 40
    shares = (0.15, 0.40, 0.30, 0.15)
    stages = list(ld or [])
    out = []
    assigned = 0
    for i, stage in enumerate(stages):
        st = dict(stage)
        raw = str(st.get('time', '') or '').strip()
        if raw:
            try:
                assigned += int(float(raw))
            except (TypeError, ValueError):
                pass
        elif i < len(shares):
            # Hatua ya mwisho inachukua kilichobaki ili jumla = muda wa somo
            if i == len(stages) - 1:
                mins = max(0, duration - assigned)
            else:
                mins = max(1, round(duration * shares[i]))
            st['time'] = str(mins)
            assigned += mins
        out.append(st)
    return out


def _build_lp_pdf(lesson, form, teacher=None, handwritten=False):
    """Build ONE lesson-plan PDF (TAMISEMI format) into a BytesIO buffer.

    Shared by the single download (download_lesson_plan_pdf) and the
    full-subject batch download (download_all_lesson_plans_pdf), so every
    lesson plan in a "Full Subject" bundle is identical in quality to the
    single-topic export.
    """
    # Helper: get value from new key or old key
    def _get(new_key, old_key, default=''):
        return lesson.get(new_key, lesson.get(old_key, default))

    # ── Create Tanzania flag watermark ──
    _tz_watermark = None
    if PILImage:
        try:
            _flag_path = os.path.join(os.path.dirname(__file__), 'static', 'curriculum', 'tz_flag.png')
            if os.path.exists(_flag_path):
                _pil_img = PILImage.open(_flag_path).convert('RGBA')
                _r, _g, _b, _a = _pil_img.split()
                _new_a = _a.point(lambda x: int(x * 0.10))
                _faded = PILImage.merge('RGBA', (_r, _g, _b, _new_a))
                _buf = BytesIO()
                _faded.save(_buf, format='PNG')
                _buf.seek(0)
                _tz_watermark = _buf
        except Exception:
            pass

    # ── Cover page: professional border drawing ──
    def _lp_cover(can, doc_obj):
        """Draw border frame with flag watermark. VETA → mistari black; level
        zingine → rangi za theme (kama mwanzo). Sura: 0=double+corners,
        1=double plain, 2=single."""
        if handwritten and _HANDWRITING_AVAILABLE:
            _pw = doc_obj.pagesize[0]; _ph = doc_obj.pagesize[1]
            can.translate(_pw/2, _ph/2)
            can.rotate(_tilt)
            can.translate(-_pw/2, -_ph/2)
        can.saveState()
        pw = doc_obj.pagesize[0]
        ph = doc_obj.pagesize[1]
        # ── Mistari ya pambizo (margin frame) — VETA: black; zingine: theme colors ──
        _frame = colors.black if _is_veta else GOLD
        _frame_inner = colors.black if _is_veta else NAVY
        if _cover_style == 2:
            # Single border (rahisi)
            can.setStrokeColor(_frame)
            can.setLineWidth(2.5)
            can.rect(30, 30, pw - 60, ph - 60)
        else:
            # Double border (outer thick + inner thin) — style 0 na 1
            can.setStrokeColor(_frame)
            can.setLineWidth(3.5)
            can.rect(30, 30, pw - 60, ph - 60)
            can.setStrokeColor(_frame_inner)
            can.setLineWidth(1.5)
            can.rect(36, 36, pw - 72, ph - 72)
            # Top accent bar
            can.setStrokeColor(_frame)
            can.setLineWidth(4)
            can.line(36, ph - 55, pw - 36, ph - 55)
            # Bottom accent bar
            can.line(36, 55, pw - 36, 55)
            if _cover_style == 0:
                # Corner squares (style 0 pekee)
                can.setFillColor(_frame)
                can.rect(36, ph - 26, 14, 8, fill=1, stroke=0)
                can.rect(pw - 50, ph - 26, 14, 8, fill=1, stroke=0)
                can.rect(36, 36, 14, 8, fill=1, stroke=0)
                can.rect(pw - 50, 36, 14, 8, fill=1, stroke=0)
        # ── Draw Tanzania flag watermark ──
        if _tz_watermark and not (handwritten and _HANDWRITING_AVAILABLE):
            try:
                _tz_watermark.seek(0)
                fw = pw * 0.45
                fh = fw * 2.0 / 3.0
                can.drawImage(_tz_watermark, pw/2 - fw/2, ph/2 - fh/2,
                              width=fw, height=fh, mask='auto')
            except Exception:
                pass
        can.restoreState()

    # ── Page header (appears from page 2 onwards) ──
    def _lp_header(can, doc_obj):
        """Draw NAME OF SCHOOL / TEACHER header bar on pages 2+."""
        if handwritten and _HANDWRITING_AVAILABLE:
            _pw = doc_obj.pagesize[0]; _ph = doc_obj.pagesize[1]
            can.translate(_pw/2, _ph/2)
            can.rotate(_tilt)
            can.translate(-_pw/2, -_ph/2)
        can.saveState()
        can.setFont(_HEAD_FONT, 7)
        can.setFillColor(NAVY)
        pw = doc_obj.pagesize[0]
        ph = doc_obj.pagesize[1]
        sn = form.get('school_name', '____________________')
        tn = form.get('teacher_name', '____________________')
        sbj = form.get('subject', '')
        cls = form.get('class_name', '')
        trm = form.get('term', '')
        yr = form.get('year', '')
        can.drawString(36, ph - 18, f"NAME OF SCHOOL: {sn}")
        can.drawCentredString(pw / 2, ph - 18, f"SUBJECT: {sbj}")
        can.drawRightString(pw - 36, ph - 18, f"CLASS: {cls}")
        can.drawString(36, ph - 30, f"TEACHER'S NAME: {tn}")
        can.drawCentredString(pw / 2, ph - 30, f"TERM: {trm}")
        can.drawRightString(pw - 36, ph - 30, f"YEAR: {yr}")
        can.setStrokeColor(GOLD)
        can.setLineWidth(0.8)
        can.line(36, ph - 34, pw - 36, ph - 34)
        can.restoreState()

    # ── Get teacher theme for PDF ──
    theme_name = getattr(teacher, 'theme', 'classic') if teacher else 'classic'
    
    THEMES = {
        'classic': {
            'primary': colors.HexColor('#0A2B5E'),
            'accent': colors.HexColor('#C8900A'),
            'accent_dark': colors.HexColor('#A67B07'),
            'light': colors.HexColor('#EEF1F6'),
            'stripe': colors.HexColor('#F4F7FF'),
            'border': colors.HexColor('#9BAAC4'),
            'light_bg': colors.HexColor('#FFFFFF'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'tanzania': {
            'primary': colors.HexColor('#1E7A34'),
            'accent': colors.HexColor('#F5C518'),
            'accent_dark': colors.HexColor('#D4A000'),
            'light': colors.HexColor('#E8F5E9'),
            'stripe': colors.HexColor('#EBF8F0'),
            'border': colors.HexColor('#6BA87B'),
            'light_bg': colors.HexColor('#F5FBF7'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'ocean': {
            'primary': colors.HexColor('#1A365D'),
            'accent': colors.HexColor('#0EA5E9'),
            'accent_dark': colors.HexColor('#0284C7'),
            'light': colors.HexColor('#E0F2FE'),
            'stripe': colors.HexColor('#E8F4FD'),
            'border': colors.HexColor('#7FB8D9'),
            'light_bg': colors.HexColor('#F4F9FD'),
            'font_size': 8.0,
            'border_width': 2.5,
        },
        'royal': {
            'primary': colors.HexColor('#4C1D95'),
            'accent': colors.HexColor('#EC4899'),
            'accent_dark': colors.HexColor('#DB2775'),
            'light': colors.HexColor('#EDE9FE'),
            'stripe': colors.HexColor('#F3EEFB'),
            'border': colors.HexColor('#B794D4'),
            'light_bg': colors.HexColor('#FAF5FF'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'executive': {
            'primary': colors.HexColor('#1F2937'),
            'accent': colors.HexColor('#9CA3AF'),
            'accent_dark': colors.HexColor('#6B7280'),
            'light': colors.HexColor('#E5E7EB'),
            'stripe': colors.HexColor('#F0F1F3'),
            'border': colors.HexColor('#B0B5BD'),
            'light_bg': colors.HexColor('#F8F9FA'),
            'font_size': 8.5,
            'border_width': 2.0,
        },
        'sunset': {
            'primary': colors.HexColor('#C2410C'),
            'accent': colors.HexColor('#FB923C'),
            'accent_dark': colors.HexColor('#EA580C'),
            'light': colors.HexColor('#FFEDD5'),
            'stripe': colors.HexColor('#FFF7ED'),
            'border': colors.HexColor('#FDBA74'),
            'light_bg': colors.HexColor('#FFF7ED'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'forest': {
            'primary': colors.HexColor('#065F46'),
            'accent': colors.HexColor('#34D399'),
            'accent_dark': colors.HexColor('#059669'),
            'light': colors.HexColor('#D1FAE5'),
            'stripe': colors.HexColor('#ECFDF5'),
            'border': colors.HexColor('#6EE7B7'),
            'light_bg': colors.HexColor('#F0FDF4'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'midnight': {
            'primary': colors.HexColor('#1E1B4B'),
            'accent': colors.HexColor('#6366F1'),
            'accent_dark': colors.HexColor('#4F46E5'),
            'light': colors.HexColor('#E0E7FF'),
            'stripe': colors.HexColor('#EEF2FF'),
            'border': colors.HexColor('#A5B4FC'),
            'light_bg': colors.HexColor('#F8FAFC'),
            'font_size': 8.0,
            'border_width': 2.5,
        },
        'cherry': {
            'primary': colors.HexColor('#9B1C1C'),
            'accent': colors.HexColor('#F43F5E'),
            'accent_dark': colors.HexColor('#E11D48'),
            'light': colors.HexColor('#FFE4E6'),
            'stripe': colors.HexColor('#FFF1F2'),
            'border': colors.HexColor('#FDA4AF'),
            'light_bg': colors.HexColor('#FFF5F6'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'safari': {
            'primary': colors.HexColor('#78350F'),
            'accent': colors.HexColor('#D97706'),
            'accent_dark': colors.HexColor('#B45309'),
            'light': colors.HexColor('#FEF3C7'),
            'stripe': colors.HexColor('#FFFBEB'),
            'border': colors.HexColor('#FCD34D'),
            'light_bg': colors.HexColor('#FFFBEB'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
        'dawn': {
            'primary': colors.HexColor('#7E22CE'),
            'accent': colors.HexColor('#D946EF'),
            'accent_dark': colors.HexColor('#C026D3'),
            'light': colors.HexColor('#F3E8FF'),
            'stripe': colors.HexColor('#FAF5FF'),
            'border': colors.HexColor('#D8B4FE'),
            'light_bg': colors.HexColor('#FDF4FF'),
            'font_size': 8.5,
            'border_width': 2.5,
        },
    }
    T = THEMES.get(theme_name, THEMES['classic'])
    _force_bw(T)  # official documents: black & white only

    # ── Mwonekano wa kudumu wa mwalimu (PDF zionekane kama za watu tofauti) ──
    _prof = _pdf_visual_profile(teacher, form.get('subject', ''), form.get('class_name', ''))
    if theme_name == 'classic':
        T = {**T, **_prof['palette'], 'light': _prof['palette']['stripe']}
        _lp_fs = _prof['font_size']
    else:
        _lp_fs = T.get('font_size', 8.5)
    _force_bw(T)  # the per-teacher palette must stay black & white too
    NAVY = T['primary']
    GOLD = T['accent']
    DARK_GOLD = T['accent_dark']
    LIGHT = T['light']
    STRIPE = T['stripe']
    BORDER = T['border']
    _BODY_FONT = _prof['font_body']
    _HEAD_FONT = _prof['font_head']
    _header_style = _prof['header_style']
    _cover_style = _prof['cover_style']
    # VETA → mistari ya pambizo black; level zingine → rangi za theme (kama mwanzo)
    _is_veta = _is_veta_level(teacher, form.get('education_level', ''), form.get('format', ''))

    # Handwritten mode → tumia font ya mkono, wino wa bluu, karatasi plain
    _ink = colors.HexColor('#000000')
    _hdr_text = colors.white
    _body_text = colors.black
    _hdr_bg = NAVY
    _muted = colors.HexColor('#555555')
    _tilt = 0
    if handwritten and _HANDWRITING_AVAILABLE:
        _BODY_FONT, _HEAD_FONT = _pick_handwriting_fonts(teacher)
        NAVY = _ink
        GOLD = _ink
        DARK_GOLD = _ink
        STRIPE = colors.white
        LIGHT = colors.white
        BORDER = _ink
        _hdr_text = _ink
        _body_text = _ink
        _muted = _ink
        _hdr_bg = colors.white
        _is_veta = False
        _tilt = ((_handwriting_seed(teacher) % 7) - 3) * 0.15
        _lp_fs = max(_lp_fs, 11)
        _header_style = (_pdf_profile_seed(teacher, '', '') // 11) % 8
        _cover_style = (_pdf_profile_seed(teacher, '', '') // 13) % 3
    _HandwrittenTable._hw_wobble = 0.6 if (handwritten and _HANDWRITING_AVAILABLE) else 0.0

    # ── Determine language mode for LP (check form data for language hint) ──
    _lp_subj = str(form.get('subject', '') or '')
    _lp_lang = str(form.get('language', '') or '')
    _lp_sw = _lp_lang == 'kiswahili' or _lp_subj.lower() in ('kiswahili', 'swahili')
    if not _lp_sw:
        # Also check via teacher's school level
        _lp_teacher_lp = teacher
        if _lp_teacher_lp and _lp_teacher_lp.school:
            _lp_sw = _is_kiswahili_mode(
                _lp_lang or getattr(_lp_teacher_lp, 'preferred_language', 'auto'),
                _lp_subj,
                _lp_teacher_lp.school.level
            )

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            rightMargin=36, leftMargin=36, topMargin=40, bottomMargin=30)
    elements = []
    _emblem = _coat_of_arms_flowable()
    if _emblem is not None:
        elements.append(_emblem)
    _lp_hw_indent = ((_handwriting_seed(teacher) % 3) if (handwritten and _HANDWRITING_AVAILABLE) else 0)
    _lp_hw_lead = ((_handwriting_seed(teacher) // 5) % 2 if (handwritten and _HANDWRITING_AVAILABLE) else 0)
    normal = ParagraphStyle('LP_N', fontName=_BODY_FONT, fontSize=_lp_fs + 0.5, leading=_lp_fs + 4.5 + _lp_hw_lead, textColor=_body_text, leftIndent=_lp_hw_indent, wordWrap='LTR', spaceAfter=3)
    section_hdr = ParagraphStyle('LP_H', fontName=_HEAD_FONT, fontSize=_lp_fs + 1.5, textColor=NAVY, spaceBefore=10, spaceAfter=4, leftIndent=_lp_hw_indent)
    cell_s = ParagraphStyle('LP_C', fontName=_BODY_FONT, fontSize=_lp_fs, leading=_lp_fs + 3 + _lp_hw_lead, textColor=_body_text, leftIndent=_lp_hw_indent, wordWrap='LTR')
    hdr_s = ParagraphStyle('LP_CH', fontName=_HEAD_FONT, fontSize=_lp_fs, leading=_lp_fs + 3 + _lp_hw_lead, textColor=_hdr_text, leftIndent=_lp_hw_indent, wordWrap='LTR', alignment=1)
    label_s = ParagraphStyle('LP_L', fontName=_HEAD_FONT, fontSize=_lp_fs, leading=_lp_fs + 3, textColor=NAVY)
    title_s = ParagraphStyle('LP_TITLE', fontName=_HEAD_FONT, fontSize=16, alignment=1, textColor=NAVY, spaceAfter=1)
    subtitle_s = ParagraphStyle('LP_SUBTITLE', fontName=_HEAD_FONT, fontSize=_lp_fs - 0.5, alignment=1, textColor=DARK_GOLD, spaceAfter=1)

    # ═══════════════════════════════════════════════════════════════════════
    # E-LOGBOOK FORMAT (BILA JEDWALI) — VETA — mpango wa somo kama orodha
    # ═══════════════════════════════════════════════════════════════════════
    if (form.get('format') or lesson.get('format') or '') == 'notable':
        elements = []
        # ── TAMISEMI Header (PMO/RALG) — ukurasa wa kwanza pekee ──
        _nb_pm = _tl("PRIME MINISTER'S OFFICE", _lp_sw)
        _nb_ralg = _tl("REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT", _lp_sw)
        elements.append(Paragraph(_nb_pm,
            ParagraphStyle('NB_MH1', fontName=_HEAD_FONT, fontSize=13, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(Paragraph(_nb_ralg,
            ParagraphStyle('NB_MH2', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(HRFlowable(width="50%", thickness=1, color=GOLD, spaceAfter=8))
        # Title
        elements.append(Paragraph(_tl("TEACHER'S LESSON PLAN", _lp_sw),
            ParagraphStyle('LP_TITLE_NB', fontName=_HEAD_FONT, fontSize=16, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(Paragraph("(Format to be used in E-Logbook. Type against each item)",
            ParagraphStyle('LP_SUB_NB', fontName=_BODY_FONT, fontSize=9, alignment=1,
                           textColor=(_ink if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#000000')), spaceAfter=10)))

        # ── Info block (hati ya E-Logbook — bila jedwali) ──
        def _dotted(value):
            v = str(value or '').strip()
            return v + (' ' + '.' * max(5, 40 - len(v)) if v else '.' * 45)

        info_items = [
            (_tl("Teacher's Name", _lp_sw), _dotted(form.get('teacher_name', ''))),
            ('Subject Name', _dotted(form.get('subject', ''))),
            ('Date', _dotted(_fmt_dmy(form.get('lesson_date')))),
            ('Class/Stream', _dotted(f"{str(form.get('class_name') or '')}{' ' + str(form.get('stream') or '') if form.get('stream') else ''}")),
            ('Period', _dotted(form.get('period', ''))),
            ('Time', _dotted(form.get('time', ''))),
            ('Number of students Registered in the Class',
             f"Male: {form.get('total_boys') or '......'}   Female: {form.get('total_girls') or '......'}   Total: {form.get('total_students') or '......'}"),
            ('Number of students Present in the Class',
             f"Male: {form.get('present_boys') or '......'}   Female: {form.get('present_girls') or '......'}   Total: {form.get('present_students') or '......'}"),
        ]
        for label, value in info_items:
            elements.append(Paragraph(
                f"<b>{label}:</b> {value}", normal))

        elements.append(Spacer(1, 8))

        # ── Vipengele 1-6 (E-Logbook) ──
        def _item(number, label, value, indent=False):
            elements.append(Paragraph(
                f"<b>{number}. {label}:</b> {value or (' ' + '.' * 45)} ", normal))

        _item(1, 'Main Topic', _dotted(form.get('topic', '')))
        _item('', 'Sub-Topic', _dotted(form.get('subtopic', '')), indent=True)
        _item(2, 'Competences', lesson.get('competences') or lesson.get('main_competence', ''))
        _item(3, 'Main Objectives', lesson.get('main_objectives') or lesson.get('specific_competence', ''))
        _item('', 'Specific Objectives', lesson.get('specific_objectives') or lesson.get('specific_activity', ''), indent=True)
        _item(4, 'Teaching Methods/Strategies', lesson.get('teaching_methods', ''))
        _item(5, 'Teaching and Learning Materials/Aids', lesson.get('teaching_resources', ''))
        _item(6, 'References', lesson.get('references', ''))

        remarks = lesson.get('remarks', '')
        if remarks:
            elements.append(Spacer(1, 6))
            elements.append(Paragraph(f"<b>Remarks:</b> {remarks}", normal))

        if handwritten and _HANDWRITING_AVAILABLE:
            _hw_vary_elements(elements, teacher)
        _build_with_page_numbers(doc, elements, _lp_cover, _lp_header)
        buffer.seek(0)
        return buffer

    # ── Cover page: decorative top lines ──
    elements.append(HRFlowable(width="100%", thickness=2.5, color=GOLD, spaceAfter=2))
    elements.append(HRFlowable(width="100%", thickness=1.2, color=NAVY, spaceAfter=10))

    # ── TAMISEMI Header (centered, bold) — bilingual ──
    _pm = _tl("PRIME MINISTER'S OFFICE", _lp_sw)
    _ralg = _tl("REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT", _lp_sw)
    _lp_title = _tl("TEACHER'S LESSON PLAN", _lp_sw)

    # Visual style ya kichwa — inategemea profile ya mwalimu (mwonekano tofauti)
    _lp_style_seed = _header_style
    if _lp_style_seed == 0:
        # Classic centered navy
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1', fontName=_HEAD_FONT, fontSize=13, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
    elif _lp_style_seed == 1:
        # Gold text on light background
        elements.append(Spacer(1, 3))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1b', fontName=_HEAD_FONT, fontSize=14, alignment=1,
                           textColor=GOLD, spaceAfter=0)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2b', fontName=_HEAD_FONT, fontSize=11, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
    elif _lp_style_seed == 2:
        # Single line combined
        elements.append(Paragraph(f"{_pm} ❖ {_ralg}",
            ParagraphStyle('MH1c', fontName=_HEAD_FONT, fontSize=9, alignment=1,
                           textColor=NAVY, spaceAfter=2)))
    elif _lp_style_seed == 3:
        # Navy with decorative border
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1d', fontName=_HEAD_FONT, fontSize=13, alignment=1,
                           textColor=NAVY, spaceAfter=0, backColor=(colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#EDEDED')))))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2d', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=GOLD, spaceAfter=2)))
    elif _lp_style_seed == 4:
        # Inline style
        elements.append(Paragraph(f"{_pm}  |  {_ralg}",
            ParagraphStyle('MH1e', fontName=_HEAD_FONT, fontSize=8, alignment=1,
                           textColor=_muted, spaceAfter=2)))
    elif _lp_style_seed == 5:
        # Navy background bar, white text
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1f', fontName=_HEAD_FONT, fontSize=14, alignment=1,                            textColor=_hdr_text, spaceAfter=1, backColor=(colors.white if handwritten and _HANDWRITING_AVAILABLE else NAVY),
                           borderPadding=3, borderWidth=0)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2f', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=GOLD, spaceAfter=2)))
    elif _lp_style_seed == 6:
        # PM kubwa juu, RALG chini kwa rangi ya accent
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(_pm,
            ParagraphStyle('MH1g', fontName=_HEAD_FONT, fontSize=15, alignment=1,
                           textColor=NAVY, spaceAfter=0)))
        elements.append(Paragraph(_ralg,
            ParagraphStyle('MH2g', fontName=_BODY_FONT, fontSize=10, alignment=1,
                           textColor=DARK_GOLD, spaceAfter=2)))
    else:
        # Compact single-line kwa rangi ya accent
        elements.append(Spacer(1, 2))
        elements.append(Paragraph(f"{_pm}  •  {_ralg}",
            ParagraphStyle('MH1h', fontName=_HEAD_FONT, fontSize=10, alignment=1,
                           textColor=NAVY, spaceAfter=1)))

    elements.append(HRFlowable(width="50%", thickness=1, color=GOLD, spaceAfter=6))

    # ── Title ──
    elements.append(Paragraph(_lp_title,
        ParagraphStyle('LP_T', fontName=_HEAD_FONT, fontSize=14, alignment=1,
                       textColor=NAVY, spaceAfter=2)))
    _term_label = _tl('Term', _lp_sw)
    _year_label = _tl('Year', _lp_sw)
    elements.append(Paragraph(
        f"{form.get('subject','')}  |  {form.get('class_name','')}  |  {_term_label} {form.get('term','')} {_year_label} {form.get('year','')}",
        ParagraphStyle('LP_S', fontName=_BODY_FONT, fontSize=9, alignment=1, textColor=_muted, spaceAfter=6)))

    # ── Cover info: styled table (bilingual labels) ──
    lbl = ParagraphStyle('lbl', fontName=_HEAD_FONT, fontSize=10, textColor=_hdr_text, leading=14)
    val = ParagraphStyle('val', fontName=_BODY_FONT, fontSize=10, textColor=_body_text, leading=14)

    def _pv(value, fallback=''):
        """Safe value for Paragraph — kamwe usipe None."""
        return str(value or fallback)

    info_rows = [
        [Paragraph(_tl("Teacher's Name", _lp_sw), lbl), Paragraph(_pv(form.get('teacher_name')), val)],
        [Paragraph(_tl('School Name', _lp_sw), lbl), Paragraph(_pv(form.get('school_name'), '____________________'), val)],
        [Paragraph(_tl('Subject', _lp_sw), lbl), Paragraph(_pv(form.get('subject')), val)],
        [Paragraph(_tl('Class', _lp_sw), lbl), Paragraph(_pv(form.get('class_name')), val)],
        [Paragraph(_tl('Term', _lp_sw), lbl), Paragraph(_pv(form.get('term')), val)],
        [Paragraph(_tl('Year', _lp_sw), lbl), Paragraph(_pv(form.get('year')), val)],
        [Paragraph(_tl('Duration', _lp_sw), lbl), Paragraph(_pv(form.get('duration')) + ' min', val)],
        [Paragraph(_tl('Topic', _lp_sw), lbl), Paragraph(_pv(form.get('topic')), val)],
    ]
    info_table = Table(info_rows, colWidths=[180, 220])
    info_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), (colors.white if handwritten and _HANDWRITING_AVAILABLE else NAVY)),
        ('TEXTCOLOR', (0, 0), (0, -1), (_hdr_text if handwritten and _HANDWRITING_AVAILABLE else colors.white)),
        ('BACKGROUND', (1, 0), (1, -1), (colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#FFFFFF'))),
        ('ROWBACKGROUNDS', (1, 0), (1, -1), [(colors.white if handwritten and _HANDWRITING_AVAILABLE else colors.HexColor('#FFFFFF')), STRIPE]),
        ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
        ('BOX', (0, 0), (-1, -1), 2, GOLD),
        ('LINEBELOW', (0, 0), (-1, 0), 1.2, GOLD),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
    ]))
    elements.append(info_table)
    # ── PageBreak: Cover page ends here, lesson content starts on page 2 ──
    elements.append(PageBreak())

    def P(txt, st=normal):
        return Paragraph(str(txt or ''), st)

    # ── Student statistics data (embedded inside the Students cell) ──
    tb = str(form.get('total_boys', '') or '—')
    tg = str(form.get('total_girls', '') or '—')
    ts = str(form.get('total_students', '') or '—')
    pb = str(form.get('present_boys', '') or '0')
    pg = str(form.get('present_girls', '') or '0')
    ps = str(form.get('present_students', '') or '0')
    ab = str(form.get('absent_boys', '') or '—')
    ag = str(form.get('absent_girls', '') or '—')
    a_stud = str(form.get('absent_students', '') or '—')
    
    # Calculate absent if not provided
    if ab == '—' and tb != '—' and pb != '—':
        try: ab = str(int(float(tb)) - int(float(pb)))
        except: pass
    if ag == '—' and tg != '—' and pg != '—':
        try: ag = str(int(float(tg)) - int(float(pg)))
        except: pass
    if a_stud == '—' and ts != '—' and ps != '—':
        try: a_stud = str(int(float(ts)) - int(float(ps)))
        except: pass
    
    reg_label = _tl('Registered', _lp_sw)
    pres_label = _tl('Present', _lp_sw)
    abs_label = _tl('Absent', _lp_sw)
    boys_label = _tl('Boys', _lp_sw)
    girls_label = _tl('Girls', _lp_sw)
    total_label = _tl('Total', _lp_sw)
    
    # Styles for embedded students stats table
    _s_hdr = ParagraphStyle('_sh', fontName=_HEAD_FONT, fontSize=7.5, textColor=colors.white, alignment=1, leading=10)
    _s_cel = ParagraphStyle('_sc', fontName=_BODY_FONT, fontSize=7.5, alignment=1, leading=10)
    _s_lbl = ParagraphStyle('_sl', fontName=_HEAD_FONT, fontSize=7.5, textColor=NAVY, leading=10)
    _s_cb  = ParagraphStyle('_cb', fontName=_HEAD_FONT, fontSize=7.5, alignment=1, leading=10, textColor=NAVY)
    
    stat_rows = [
        [Paragraph('', _s_hdr), Paragraph(f'<b>{reg_label}</b>', _s_hdr), Paragraph(f'<b>{pres_label}</b>', _s_hdr), Paragraph(f'<b>{abs_label}</b>', _s_hdr)],
        [Paragraph(f'{boys_label}', _s_lbl),        Paragraph(tb, _s_cel),                 Paragraph(pb, _s_cel),                 Paragraph(ab, _s_cel)],
        [Paragraph(f'{girls_label}', _s_lbl),       Paragraph(tg, _s_cel),                 Paragraph(pg, _s_cel),                 Paragraph(ag, _s_cel)],
        [Paragraph(f'{total_label}', _s_cb),         Paragraph(ts, _s_cb),                  Paragraph(ps, _s_cb),                  Paragraph(a_stud, _s_cb)],
    ]
    stat_inner = Table(stat_rows, colWidths=[48, 48, 48, 44])
    stat_inner.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), _hdr_bg),
        ('BACKGROUND', (0, 1), (0, -1), LIGHT),
        ('GRID', (0, 0), (-1, -1), 0.3, BORDER),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ]))

    meta_rows = [
        [P(_tl('Teacher', _lp_sw), label_s), P(form.get('teacher_name', '')),
         P(_tl('Subject', _lp_sw), label_s), P(form.get('subject', ''))],
        [P(_tl('Class', _lp_sw), label_s), P(form.get('class_name', '')),
         P(_tl('Term/Year', _lp_sw), label_s), P(f"{_tl('Term', _lp_sw)} {form.get('term','')} {form.get('year','')}")],
        [P(_tl('Topic', _lp_sw), label_s), P(form.get('topic', '')),
         P(_tl('Subtopic', _lp_sw), label_s), P(form.get('subtopic', ''))],
        [P(_tl('Duration', _lp_sw), label_s), P(f"{form.get('duration','')} min"),
         P(_tl('Date', _lp_sw), label_s), P(_fmt_dmy(form.get('lesson_date')))],
        [P(_tl('Students', _lp_sw), label_s),
         stat_inner, P(''), P('')],
    ]
    meta_tbl = Table(meta_rows, colWidths=[72, 188, 72, 191])
    meta_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), LIGHT),
        ('BACKGROUND', (2, 0), (2, -1), LIGHT),
        ('GRID', (0, 0), (-1, -1), 0.4, BORDER),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('LINEBELOW', (0, -1), (-1, -1), 1.2, GOLD),
    ]))
    elements.append(meta_tbl)
    elements.append(Spacer(1, 10))

    for label, key, fallback in [('Main Competence', 'main_competence', ''),
                       ('Specific Competence', 'specific_competence', ''),
                       ('Main Activity', 'main_activity', ''),
                       ('Specific Activity', 'specific_activity', 'previous_knowledge')]:
        val = lesson.get(key, lesson.get(fallback, '')) if fallback else lesson.get(key, '')
        if val:
            elements.append(Paragraph(f"<b>{_tl(label, _lp_sw)}:</b>  {val}", normal))

    # Teaching & Learning Resources
    tlr = lesson.get('teaching_resources', '')
    if tlr:
        elements.append(Paragraph(_tl('Teaching & Learning Resources', _lp_sw), section_hdr))
        if isinstance(tlr, list):
            for item in tlr:
                elements.append(Paragraph(f"<bullet>•</bullet> {item}",
                    ParagraphStyle('LP_B', fontName=_BODY_FONT, fontSize=9, leading=13, leftIndent=14, wordWrap='LTR')))
        else:
            elements.append(Paragraph(f"{tlr}", normal))

    # References
    ref = lesson.get('references', '')
    if ref:
        elements.append(Paragraph(_tl('References', _lp_sw), section_hdr))
        elements.append(Paragraph(f"{ref}", normal))

    ld = _fill_iddr_times(lesson.get('lesson_development', []), (form or {}).get('duration'))
    if ld:
        elements.append(Paragraph(_tl('Lesson Development (IDDR Model)', _lp_sw), section_hdr))
        ld_headers = [_tl('Stage', _lp_sw), _tl('Time', _lp_sw), _tl('Teaching Activities', _lp_sw), _tl('Learning Activities', _lp_sw), _tl('Assessment Criteria', _lp_sw)]
        ld_data = [[Paragraph(h, hdr_s) for h in ld_headers]]
        for i, stage in enumerate(ld):
            bg = colors.white if i % 2 == 0 else STRIPE
            ld_data.append([
                Paragraph(str(stage.get('stage', stage.get('phase', '')) or ''), cell_s),
                Paragraph(str(stage.get('time', '') or ''), cell_s),
                Paragraph(str(stage.get('teaching_activities', stage.get('teacher_activities', '')) or ''), cell_s),
                Paragraph(str(stage.get('learning_activities', stage.get('student_activities', '')) or ''), cell_s),
                Paragraph(str(stage.get('assessment_criteria', '') or ''), cell_s),
            ])
        # Jumla ya dakika — lazima ilingane na muda wa somo
        _mins = []
        for row in ld_data[1:]:
            try:
                _mins.append(int(float(row[1].text)))
            except (TypeError, ValueError):
                pass
        if _mins and len(_mins) == len(ld) and sum(_mins) > 0:
            _unit = 'dakika' if _lp_sw else 'min'
            ld_data.append([
                Paragraph(_tl('Total', _lp_sw), cell_s),
                Paragraph(f"{sum(_mins)} {_unit}", cell_s),
                Paragraph('', cell_s), Paragraph('', cell_s), Paragraph('', cell_s),
            ])
        ld_tbl = Table(ld_data, colWidths=[72, 38, 118, 118, 105], repeatRows=1)
        ld_ts = [
            ('BACKGROUND', (0, 0), (-1, 0), _hdr_bg),
            ('LINEBELOW', (0, 0), (-1, 0), 1.2, GOLD),
            ('GRID', (0, 0), (-1, -1), 0.4, BORDER),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]
        for i in range(1, len(ld_data)):
            ld_ts.append(('BACKGROUND', (0, i), (-1, i), STRIPE if i % 2 == 0 else colors.white))
        ld_tbl.setStyle(TableStyle(ld_ts))
        elements.append(ld_tbl)

    remarks = lesson.get('remarks', '')
    if remarks:
        elements.append(Spacer(1, 8))
        elements.append(Paragraph(_tl('Remarks', _lp_sw), section_hdr))
        if isinstance(remarks, dict):
            for label, key in [('1. Strength', 'strength'), ('2. Weakness', 'weakness'), ('3. Way Forward', 'way_forward')]:
                val = remarks.get(key, '') or '...............................................'
                elements.append(Paragraph(f"<b>{_tl(label, _lp_sw)}:</b>  {val}", normal))
        else:
            elements.append(Paragraph(str(remarks), normal))

    if handwritten and _HANDWRITING_AVAILABLE:
        _hw_vary_elements(elements, teacher)
    _build_with_page_numbers(doc, elements, _lp_cover, _lp_header)
    buffer.seek(0)
    return buffer


def download_lesson_plan_pdf(request):
    """Export Lesson Plan as PDF — supports new Tanzanian format + old format."""
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)

    data = json.loads(request.body)
    lesson = data.get('lesson_data', {})
    form = data.get('form_data', {})

    teacher = get_tlm_teacher(request)
    handwritten = bool(data.get('handwritten'))
    buffer = _build_lp_pdf(lesson, form, teacher, handwritten=handwritten)
    safe_name = f"LessonPlan_{form.get('subject','')}_{form.get('topic','')}".replace(' ', '_')
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.pdf"'
    return response


def _coat_of_arms_flowable(width=52):
    """Coat of arms for the cover of the official PDFs (Hati 1 §1)."""
    import os
    from django.conf import settings
    from reportlab.platypus import Image
    from reportlab.lib.utils import ImageReader

    path = os.path.join(str(getattr(settings, 'BASE_DIR', '') or ''),
                        'field_app', 'static', 'images', 'tz_coat_of_arms.png')
    if not os.path.exists(path):
        return None
    try:
        iw, ih = ImageReader(path).getSize()
    except Exception:
        return None
    img = Image(path, width=width, height=width * (ih / float(iw or 1)))
    img.hAlign = 'CENTER'
    return img


def _build_with_page_numbers(doc, elements, on_first=None, on_later=None):
    """Build an official PDF with the footer "Ukurasa X kati ya Y" (Hati 1 §1).

    A quick first pass counts the pages, the real pass then prints the total.
    """
    import copy

    props = dict(pagesize=doc.pagesize, leftMargin=doc.leftMargin,
                 rightMargin=doc.rightMargin, topMargin=doc.topMargin,
                 bottomMargin=doc.bottomMargin)
    total = [0]

    def footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont('Times-Roman', 8)
        canvas.drawCentredString(doc_.pagesize[0] / 2.0, 12,
                                 'Ukurasa %d kati ya %d' % (doc_.page, total[0]))
        canvas.restoreState()

    probe = SimpleDocTemplate(BytesIO(), **props)
    probe.build(copy.deepcopy(elements), onFirstPage=footer, onLaterPages=footer)
    total[0] = probe.page

    def first(canvas, doc_):
        if on_first:
            on_first(canvas, doc_)
        footer(canvas, doc_)

    def later(canvas, doc_):
        if on_later:
            on_later(canvas, doc_)
        footer(canvas, doc_)

    doc.build(elements, onFirstPage=first, onLaterPages=later)
    return doc


def _fmt_dmy(value):
    """Print official dates as dd/mm/yyyy (Hati 1 §4.5)."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime('%d/%m/%Y')
    text = str(value or '').strip()
    if not text:
        return timezone.now().date().strftime('%d/%m/%Y')
    try:
        return date.fromisoformat(text[:10]).strftime('%d/%m/%Y')
    except ValueError:
        return text


def _lp_to_dicts(lp):
    """Convert a saved LessonPlan row to the lesson_data/form_data dicts that
    the PDF builder expects (same shape as ajax_load_lesson_by_id)."""
    fmt = getattr(lp, 'format', 'table') or 'table'
    lesson_data = {
        'lesson_title': f"{lp.subject.name} - {lp.topic}",
        'format': fmt,
        'main_competence': lp.main_competence,
        'specific_competence': lp.specific_competence,
        'main_activity': None,  # Not stored in old model
        'specific_activity': lp.previous_knowledge or '',
        'previous_knowledge': lp.previous_knowledge,
        'learning_objectives': lp.learning_objectives,
        'teaching_methods': lp.teaching_methods,
        'teaching_resources': lp.teaching_resources,
        'references': None,  # Not stored in old model
        'lesson_development': lp.lesson_development,
        'remarks': lp.remarks,
    }
    if fmt == 'notable':
        # Reconstruct E-Logbook keys from the saved model fields
        lesson_data.update({
            'competences': lp.main_competence or '',
            'main_objectives': lp.specific_competence or '',
            'specific_objectives': lp.previous_knowledge or (
                '\n'.join(o for o in (lp.learning_objectives or []) if o)
            ),
            'teaching_methods': ', '.join(m for m in (lp.teaching_methods or []) if m),
        })
    form_data = {
        'subject': lp.subject.name, 'class_name': lp.class_name,
        'term': lp.term, 'year': lp.year, 'topic': lp.topic,
        'subtopic': lp.subtopic or '', 'teacher_name': lp.teacher_name,
        'duration': str(lp.duration),  # Must be string for PDF generator
        'school_name': lp.school.name if lp.school else '',
        'lesson_date': lp.date.isoformat() if lp.date else '',
        'total_students': lp.total_students or ((lp.total_boys or 0) + (lp.total_girls or 0)),
        'present_students': lp.present_students or ((lp.present_boys or 0) + (lp.present_girls or 0)),
        'total_boys': lp.total_boys or '',
        'total_girls': lp.total_girls or '',
        'present_boys': lp.present_boys or '',
        'present_girls': lp.present_girls or '',
        'format': fmt,
    }
    return lesson_data, form_data


def download_all_lesson_plans_pdf(request):
    """Batch export — ALL lesson plans in ONE PDF (each LP starts its own page).

    Accepts POST JSON:
      {"lp_ids": [1,2,3]}                          → exactly those lesson plans, or
      {"subject_id": 15, "class_name": "Form 2"}  → latest LP per topic for this teacher+subject+class

    Every lesson plan is rendered with the same TAMISEMI template as the single
    download, then merged into a single PDF via pypdfium2.
    """
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)

    teacher = get_tlm_teacher(request)
    if not teacher:
        return HttpResponse("Unauthorized", status=401)

    try:
        data = json.loads(request.body)
    except Exception:
        data = {}
    handwritten = bool(data.get('handwritten'))
    lp_ids = data.get('lp_ids') or []
    subject_id = data.get('subject_id')
    class_name = (data.get('class_name') or '').strip()

    qs = LessonPlan.objects.select_related('subject', 'school').filter(
        teacher_name=teacher.full_name, school=teacher.school
    )

    if lp_ids:
        lps = list(qs.filter(id__in=lp_ids).order_by('id'))
    elif subject_id and class_name:
        # Keep the LATEST LP per topic (full-subject re-runs may have duplicates),
        # then sort by syllabus topic order so the PDF follows the syllabus.
        latest = {}
        for lp in qs.filter(subject_id=subject_id, class_name__iexact=class_name).order_by('-created_at'):
            if lp.topic not in latest:
                latest[lp.topic] = lp
        order_map = {}
        for t in SubjectTopic.objects.filter(subject_id=subject_id, class_name__iexact=class_name):
            order_map[t.name.lower()] = t.order
        lps = list(latest.values())
        lps.sort(key=lambda lp: order_map.get((lp.topic or '').lower(), 9999))
    else:
        return HttpResponse("lp_ids au subject_id+class_name vinahitajika", status=400)

    if not lps:
        return HttpResponse("Hakuna lesson plans zilizopatikana", status=404)

    import pypdfium2 as pdfium

    merged = pdfium.PdfDocument.new()
    buffers = []
    for lp in lps:
        lesson_data, form_data = _lp_to_dicts(lp)
        buf = _build_lp_pdf(lesson_data, form_data, teacher, handwritten=handwritten)
        buffers.append(buf)
        src = pdfium.PdfDocument(buf)  # buffers stay alive until save()
        merged.import_pages(src)
        src.close()

    out = BytesIO()
    merged.save(out)
    merged.close()
    first = lps[0]
    subject_name = first.subject.name if first.subject else 'All'
    safe_name = f"All_Lesson_Plans_{subject_name}_{first.class_name}".replace(' ', '_')
    response = HttpResponse(out.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.pdf"'
    return response


def download_lesson_plan_word(request):
    """Export Lesson Plan as Word (.docx)."""
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)

    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import RGBColor

    data = json.loads(request.body)
    lesson = data.get('lesson_data', {})
    form = data.get('form_data', {})

    fmt = form.get('format') or lesson.get('format') or 'table'
    if fmt == 'notable':
        # ── E-Logbook format (bila jedwali) — VETA ──
        doc = Document()
        h = doc.add_heading('LESSON PLAN', 0)
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        sub = doc.add_paragraph()
        sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = sub.add_run('(Format to be used in E-Logbook. Type against each item)')
        r.italic = True
        r.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)

        def _add_line(label, value):
            p = doc.add_paragraph()
            p.add_run(f"{label}: ").bold = True
            p.add_run(str(value or (' .' * 24)))

        _add_line("Teacher's Name", form.get('teacher_name', ''))
        _add_line('Subject Name', form.get('subject', ''))
        _add_line('Date', str(timezone.now().date()))
        _add_line('Class/Stream', f"{form.get('class_name','')} {form.get('stream','') or ''}".strip())
        _add_line('Period', form.get('period', ''))
        _add_line('Time', form.get('time', ''))
        _add_line('Number of students Registered in the Class',
                  f"Male: {form.get('total_boys') or '......'}   Female: {form.get('total_girls') or '......'}   Total: {form.get('total_students') or '......'}")
        _add_line('Number of students Present in the Class',
                  f"Male: {form.get('present_boys') or '......'}   Female: {form.get('present_girls') or '......'}   Total: {form.get('present_students') or '......'}")
        doc.add_paragraph()

        def _add_item(number, label, value):
            p = doc.add_paragraph()
            p.add_run(f"{number}. {label}: ").bold = True
            p.add_run(str(value or (' .' * 24)))

        _add_item(1, 'Main Topic', form.get('topic', ''))
        p = doc.add_paragraph()
        p.add_run('    Sub-Topic: ').bold = True
        p.add_run(str(form.get('subtopic', '') or (' .' * 24)))
        _add_item(2, 'Competences', lesson.get('competences') or lesson.get('main_competence', ''))
        _add_item(3, 'Main Objectives', lesson.get('main_objectives') or lesson.get('specific_competence', ''))
        p = doc.add_paragraph()
        p.add_run('    Specific Objectives: ').bold = True
        p.add_run(str(lesson.get('specific_objectives') or lesson.get('specific_activity', '') or (' .' * 24)))
        _add_item(4, 'Teaching Methods/Strategies', lesson.get('teaching_methods', ''))
        _add_item(5, 'Teaching and Learning Materials/Aids', lesson.get('teaching_resources', ''))
        _add_item(6, 'References', lesson.get('references', ''))

        remarks = lesson.get('remarks', '')
        if remarks:
            doc.add_paragraph()
            p = doc.add_paragraph()
            p.add_run('Remarks: ').bold = True
            p.add_run(str(remarks))

        buffer = BytesIO()
        doc.save(buffer)
        buffer.seek(0)
        safe_name = f"LessonPlan_{form.get('subject','')}_{form.get('topic','')}".replace(' ', '_')
        response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        response['Content-Disposition'] = f'attachment; filename="{safe_name}.docx"'
        return response

    doc = Document()
    doc.add_heading('LESSON PLAN', 0).alignment = WD_ALIGN_PARAGRAPH.CENTER

    meta_table = doc.add_table(rows=5, cols=4)
    meta_table.style = 'Table Grid'
    rows = meta_table.rows

    def _set(r, c, text, bold=False):
        cell = rows[r].cells[c]
        cell.text = text
        if bold and cell.paragraphs[0].runs:
            cell.paragraphs[0].runs[0].bold = True

    # Determine language mode
    _lp_sw_word = form.get('language', '') == 'kiswahili' or form.get('subject', '').lower() in ('kiswahili', 'swahili')

    _set(0, 0, _tl('Teacher', _lp_sw_word) + ':', True)
    _set(0, 1, form.get('teacher_name', ''))
    _set(0, 2, _tl('Subject', _lp_sw_word) + ':', True)
    _set(0, 3, form.get('subject', ''))
    _set(1, 0, _tl('Class', _lp_sw_word) + ':', True)
    _set(1, 1, form.get('class_name', ''))
    _set(1, 2, _tl('Term/Year', _lp_sw_word) + ':', True)
    _set(1, 3, f"{_tl('Term', _lp_sw_word)} {form.get('term','')} {form.get('year','')}")
    _set(2, 0, _tl('Topic', _lp_sw_word) + ':', True)
    _set(2, 1, form.get('topic', ''))
    _set(2, 2, _tl('Subtopic', _lp_sw_word) + ':', True)
    _set(2, 3, form.get('subtopic', ''))
    _set(3, 0, _tl('Duration', _lp_sw_word) + ':', True)
    _set(3, 1, f"{form.get('duration','')} min")
    _set(3, 2, _tl('Date', _lp_sw_word) + ':', True)
    _set(3, 3, str(timezone.now().date()))
    _set(4, 0, _tl('Students', _lp_sw_word) + ':', True)
    tb = form.get('total_boys', '')
    tg = form.get('total_girls', '')
    ts = form.get('total_students', '')
    pb = form.get('present_boys', '')
    pg = form.get('present_girls', '')
    ps = form.get('present_students', '')
    _set(4, 1, f"{_tl('Students', _lp_sw_word)} — B:{tb} G:{tg} T:{ts}")

    doc.add_paragraph()

    for label, key in [('Main Competence', 'main_competence'),
                       ('Specific Competence', 'specific_competence'),
                       ('Main Activity', 'main_activity'),
                       ('Specific Activity', 'specific_activity')]:
        val = lesson.get(key, '')
        if not val:
            val = lesson.get({'Main Activity': None, 'Specific Activity': 'previous_knowledge'}.get(key, ''), '')
        if val:
            p = doc.add_paragraph()
            p.add_run(f"{label}: ").bold = True
            p.add_run(str(val))

    # Teaching & Learning Resources
    tlr = lesson.get('teaching_resources', '')
    if tlr:
        doc.add_heading('Teaching & Learning Resources', level=2)
        if isinstance(tlr, list):
            for item in tlr:
                doc.add_paragraph(str(item), style='List Bullet')
        else:
            doc.add_paragraph(str(tlr))

    # References
    ref = lesson.get('references', '')
    if ref:
        p = doc.add_paragraph()
        p.add_run('References: ').bold = True
        p.add_run(str(ref))

    ld = _fill_iddr_times(lesson.get('lesson_development', []), (form or {}).get('duration'))
    if ld:
        doc.add_heading('Lesson Development (IDDR Model)', level=2)
        ld_table = doc.add_table(rows=1, cols=5)
        ld_table.style = 'Table Grid'
        hdr = ld_table.rows[0].cells
        for i, h in enumerate(['Stage', 'Time', 'Teaching Activities', 'Learning Activities', 'Assessment Criteria']):
            hdr[i].text = h
            hdr[i].paragraphs[0].runs[0].bold = True
        for stage in ld:
            row = ld_table.add_row().cells
            row[0].text = stage.get('stage', stage.get('phase', ''))
            row[1].text = stage.get('time', '')
            row[2].text = stage.get('teaching_activities', stage.get('teacher_activities', ''))
            row[3].text = stage.get('learning_activities', stage.get('student_activities', ''))
            row[4].text = stage.get('assessment_criteria', '')
            row[4].text = stage.get('assessment_criteria', '')

    remarks = lesson.get('remarks', '')
    if remarks:
        doc.add_heading('Remarks', level=2)
        if isinstance(remarks, dict):
            for label, key in [('1. Strength', 'strength'), ('2. Weakness', 'weakness'), ('3. Way Forward', 'way_forward')]:
                p = doc.add_paragraph()
                p.add_run(f"{label}: ").bold = True
                p.add_run(remarks.get(key, '') or '...............................................')
        else:
            p = doc.add_paragraph()
            p.add_run('Remarks: ').bold = True
            p.add_run(str(remarks))

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    safe_name = f"LessonPlan_{form.get('subject','')}_{form.get('topic','')}".replace(' ', '_')
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.docx"'
    return response


# =============================================================================
# SAVE EDITED SCHEME / LESSON PLAN
# =============================================================================

@require_POST
def ajax_save_scheme_edits(request):
    """Save edited scheme data back to DB."""
    try:
        data = json.loads(request.body)
        scheme_id = data.get('saved_id')
        scheme_data = data.get('scheme_data', [])
        
        if not scheme_data:
            return JsonResponse({'success': False, 'error': 'Hakuna data'}, status=400)
        
        fmt = data.get('format', '')
        if scheme_id:
            try:
                scheme = SchemeOfWork.objects.get(id=scheme_id)
                scheme.scheme_data = scheme_data
                if fmt in ('table', 'notable'):
                    scheme.format = fmt
                    scheme.save(update_fields=['scheme_data', 'format'])
                else:
                    scheme.save(update_fields=['scheme_data'])
            except SchemeOfWork.DoesNotExist:
                pass
        
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


@require_POST
def ajax_save_lesson_edits(request):
    """Save edited lesson plan data back to DB (supports new + old key formats)."""
    try:
        data = json.loads(request.body)
        lesson_id = data.get('saved_id')
        lesson_data = data.get('lesson_data', {})
        form_data = data.get('form_data', {})
        
        if lesson_id:
            try:
                lp = LessonPlan.objects.get(id=lesson_id)
                # Map new keys AND old keys to DB fields
                # Main competence
                if lesson_data.get('main_competence'):
                    lp.main_competence = lesson_data['main_competence']
                # Specific competence
                if lesson_data.get('specific_competence'):
                    lp.specific_competence = lesson_data['specific_competence']
                # Previous knowledge (new: specific_activity, old: previous_knowledge)
                spec_act = lesson_data.get('specific_activity', lesson_data.get('previous_knowledge', ''))
                if spec_act:
                    lp.previous_knowledge = spec_act
                # Learning objectives (new data may not have this)
                if lesson_data.get('learning_objectives'):
                    lp.learning_objectives = lesson_data['learning_objectives']
                elif spec_act:
                    lp.learning_objectives = [spec_act]
                # Teaching methods (new data may not have this)
                if lesson_data.get('teaching_methods'):
                    _tm = lesson_data['teaching_methods']
                    if isinstance(_tm, str):
                        lp.teaching_methods = [x.strip() for x in _tm.split(',') if x.strip()]
                    else:
                        lp.teaching_methods = _tm
                # E-Logbook (notable) fields — map kwenye DB fields
                if lesson_data.get('competences'):
                    lp.main_competence = lesson_data['competences']
                if lesson_data.get('main_objectives'):
                    lp.specific_competence = lesson_data['main_objectives']
                if lesson_data.get('specific_objectives'):
                    _spec = lesson_data['specific_objectives']
                    lp.previous_knowledge = _spec
                    lp.learning_objectives = [s.strip() for s in re.split(r'[\n\r]+', str(_spec)) if s.strip()] or lp.learning_objectives
                # Teaching resources (new: string, old: array)
                tlr = lesson_data.get('teaching_resources', '')
                if tlr:
                    if isinstance(tlr, str):
                        lp.teaching_resources = [tlr]
                    else:
                        lp.teaching_resources = tlr
                # Lesson development - map new keys to old keys for DB storage
                if lesson_data.get('lesson_development'):
                    mapped_dev = []
                    for stage in lesson_data['lesson_development']:
                        mapped_dev.append({
                            'stage': stage.get('stage', stage.get('phase', '')),
                            'time': stage.get('time', ''),
                            'teacher_activities': stage.get('teaching_activities', stage.get('teacher_activities', '')),
                            'student_activities': stage.get('learning_activities', stage.get('student_activities', '')),
                            'methods': stage.get('methods', ''),
                            'assessment_criteria': stage.get('assessment_criteria', ''),
                        })
                    lp.lesson_development = mapped_dev
                # Remarks (new: string, old: dict with strength/weakness/way_forward)
                if lesson_data.get('remarks'):
                    lp.remarks = lesson_data['remarks']
                # Format: table / notable (E-Logbook)
                _fmt = form_data.get('format') or lesson_data.get('format')
                if _fmt in ('table', 'notable'):
                    lp.format = _fmt
                # Teacher name
                if form_data.get('teacher_name'):
                    lp.teacher_name = form_data['teacher_name']
                # Topic
                if form_data.get('topic'):
                    lp.topic = form_data['topic']
                # Subtopic
                if form_data.get('subtopic') is not None:
                    lp.subtopic = form_data['subtopic']
                # Student statistics breakdown
                if form_data.get('total_boys'):
                    lp.total_boys = int(form_data['total_boys'])
                if form_data.get('total_girls'):
                    lp.total_girls = int(form_data['total_girls'])
                if form_data.get('present_boys'):
                    lp.present_boys = int(form_data['present_boys'])
                if form_data.get('present_girls'):
                    lp.present_girls = int(form_data['present_girls'])
                if form_data.get('total_students'):
                    lp.total_students = int(form_data['total_students'])
                if form_data.get('present_students'):
                    lp.present_students = int(form_data['present_students'])
                lp.save()
            except LessonPlan.DoesNotExist:
                pass
        
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


def ajax_load_saved_lessonplan(request):
    """Load most recent saved LessonPlan from DB (works for both Django users & TLM teachers)."""
    try:
        tlm_teacher = get_tlm_teacher(request)
        lp = None
        if request.user.is_authenticated and _is_curriculum_user(request.user):
            try:
                student = StudentTeacher.objects.get(user=request.user)
                lp = (LessonPlan.objects
                      .filter(student=student)
                      .select_related('subject')
                      .order_by('-created_at')
                      .first())
            except StudentTeacher.DoesNotExist:
                pass
        if not lp and tlm_teacher and tlm_teacher.school:
            lp = (LessonPlan.objects
                  .filter(school=tlm_teacher.school, teacher_name=tlm_teacher.full_name)
                  .select_related('subject')
                  .order_by('-created_at')
                  .first())
        if not lp:
            return JsonResponse({'success': False, 'error': 'Hakuna mpango wa somo uliohifadhiwa.'}, status=404)
        if not lp.lesson_development and getattr(lp, 'format', 'table') != 'notable':
            return JsonResponse({'success': False, 'error': 'Hakuna mpango wa somo uliohifadhiwa.'}, status=404)
        lesson_data, form_data = _lp_to_dicts(lp)
        return JsonResponse({'success': True, 'data': lesson_data, 'form_data': form_data, 'saved_id': lp.id})
    except StudentTeacher.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Wasifu haupatikani.'}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': 'Hitilafu: ' + str(e)[:200]}, status=500)


def ajax_load_lesson_by_id(request, lesson_id):
    """Load a specific LessonPlan by ID for viewing/editing from the library."""
    try:
        lp = LessonPlan.objects.select_related('subject', 'school').get(id=lesson_id)
        if not lp.lesson_development and getattr(lp, 'format', 'table') != 'notable':
            return JsonResponse({'success': False, 'error': 'Lesson Plan haina data.'}, status=404)
        lesson_data, form_data = _lp_to_dicts(lp)
        return JsonResponse({'success': True, 'data': lesson_data, 'form_data': form_data, 'saved_id': lp.id})
    except LessonPlan.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Lesson Plan haipatikani.'}, status=404)


# =============================================================================
# LOGBOOK — works for BOTH TLM teachers (session-based) and authenticated IMS users
# =============================================================================

def _tlm_subjects(teacher):
    """Subjects suitable for the TLM teacher's school level."""
    school_level = teacher.school.level if teacher and teacher.school else ''
    if school_level:
        sl = school_level.lower()
        if 'primary' in sl:
            return Subject.objects.filter(level='primary').order_by('name')
        if 'advanced' in sl or 'a level' in sl:
            return Subject.objects.filter(level='advanced').order_by('name')
        if 'technical' in sl or 'veta' in sl:
            return Subject.objects.filter(level='technical').order_by('name')
        if 'secondary' in sl:
            return Subject.objects.filter(level='secondary').order_by('name')
    return Subject.objects.all().order_by('name')


def _term_month_week(date_obj):
    """Map a date to the official Tanzanian school Term / Month / Week.
    Term I: Jan-Apr, Term II: May-Aug, Term III: Sep-Dec (TAMISEMI calendar)."""
    m = date_obj.month
    if 1 <= m <= 4:
        term, term_start = 'I', date_obj.replace(month=1, day=1)
    elif 5 <= m <= 8:
        term, term_start = 'II', date_obj.replace(month=5, day=1)
    else:
        term, term_start = 'III', date_obj.replace(month=9, day=1)
    week_num = ((date_obj - term_start).days // 7) + 1
    month_names = ['', 'Januari', 'Februari', 'Machi', 'Aprili', 'Mei', 'Juni',
                   'Julai', 'Agosti', 'Septemba', 'Oktoba', 'Novemba', 'Desemba']
    return term, month_names[m], f"Wiki {week_num}"


def _tlm_logbook_context(teacher, today, just_submitted=False, just_entry=None, edit_entry=None):
    """Context for the TLM subject log-book page (official per-topic format).
    Includes PDF download counts + recent topic entries so the whole logbook
    experience lives on ONE page (no separate Historia / Pakua pages)."""
    days_swahili = {0: 'Jumatatu', 1: 'Jumanne', 2: 'Jumatano', 3: 'Alhamisi', 4: 'Ijumaa'}
    days_english = {0: 'Monday', 1: 'Tuesday', 2: 'Wednesday', 3: 'Thursday', 4: 'Friday'}
    school = teacher.school

    # ── PDF download counts + mini history (cached 2 min; invalidated on save) ──
    counts_key = f'curriculum_logbook_counts_{teacher.id}'
    counts = cache.get(counts_key)
    if counts is None:
        entries_qs = TLMTopicLogbook.objects.filter(teacher=teacher)
        recent_entries = list(entries_qs.select_related('subject').order_by('-date_ended', '-created_at')[:5])
        counts = {
            'month': entries_qs.filter(
                date_ended__year=today.year, date_ended__month=today.month
            ).count(),
            'total': entries_qs.count(),
            'recent_entries': recent_entries,
        }
        cache.set(counts_key, counts, _CACHE_LOGBOOK_COUNTS)

    # Chronological order (kama daftari rasmi) — Term I → II → III, kwa mpangilio
    # wa tarehe ndani ya kila term. Hivyo {% regroup ... by term %} inafanya kazi
    # vizuri kwenye template na jedwali linapangilia sawa.
    all_entries = list(
        TLMTopicLogbook.objects.filter(teacher=teacher)
        .select_related('subject', 'school')
        .order_by('date_ended', 'main_topic')[:200]
    )

    return {
        'form': None,
        'student': None,
        'logbook_entry': None,
        'today': today,
        'today_name': days_swahili.get(today.weekday(), 'Leo'),
        'today_name_en': days_english.get(today.weekday(), 'Today'),
        'school': school,
        'subjects': _tlm_subjects(teacher),
        'teacher': teacher,
        'preferred_language': getattr(teacher, 'preferred_language', 'auto'),
        'tlm_teacher_name': teacher.full_name,
        'tlm_school_name': school.name if school else '',
        'tlm_subject_name': teacher.subject.name if teacher.subject else '',
        'tlm_class_name': teacher.class_name or '',
        'term_choices': TLMTopicLogbook.TERM_CHOICES,
        'today_iso': today.isoformat(),
        # ── ONE-PAGE logbook extras ──
        'just_submitted': just_submitted,
        'just_entry': just_entry,
        'edit_entry': edit_entry,
        'recent_entries': counts['recent_entries'],
        'month_entries_count': counts['month'],
        'total_entries_count': counts['total'],
        'topic_entries': all_entries,
    }


def submit_logbook(request):
    """
    Submit daily logbook entry — ONE-PAGE experience.
    After saving, the same page re-renders with a success panel + PDF download
    buttons right there (no separate Historia / Pakua pages).
    FIX: TLM teachers (session-based, no Django login) no longer get redirected
    to the student dashboard — they use TLMLogbookEntry directly.
    """
    today = timezone.now().date()
    teacher = get_tlm_teacher(request)

    days_swahili = {0: 'Jumatatu', 1: 'Jumanne', 2: 'Jumatano', 3: 'Alhamisi', 4: 'Ijumaa'}
    days_english = {0: 'Monday', 1: 'Tuesday', 2: 'Wednesday', 3: 'Thursday', 4: 'Friday'}

    # ── TLM TEACHER FLOW (session-based, NO Django login needed) ──
    if teacher:
        # Official Subject Log-Book: teacher fills ONE ROW per completed topic.
        # (No weekend restriction — topics can be completed any day.)
        school = teacher.school

        # Edit or delete actions
        edit_id = request.GET.get('edit')
        delete_id = request.GET.get('delete')
        edit_entry = None
        if edit_id:
            edit_entry = TLMTopicLogbook.objects.filter(id=edit_id, teacher=teacher).first()
        if delete_id:
            TLMTopicLogbook.objects.filter(id=delete_id, teacher=teacher).delete()
            cache.delete(f'curriculum_logbook_counts_{teacher.id}')
            messages.info(request, "🗑️ Rekodi ya topic imefutwa.")
            return redirect(reverse('curriculum:submit_logbook'))

        if request.method == 'POST':
            entry_id = request.POST.get('entry_id', '')
            entry = None
            if entry_id:
                entry = TLMTopicLogbook.objects.filter(id=entry_id, teacher=teacher).first()
            if entry is None:
                entry = TLMTopicLogbook(teacher=teacher, school=school)

            entry.school = school
            subject_id = request.POST.get('subject_id', '')
            entry.subject = Subject.objects.filter(id=subject_id).first() if subject_id else teacher.subject
            entry.class_name = request.POST.get('class_name', '').strip() or teacher.class_name or ''
            entry.main_topic = request.POST.get('main_topic', '').strip()
            entry.subtopic = request.POST.get('subtopic', '').strip()

            # Dates (start + ended)
            try:
                entry.date_started = datetime.strptime(request.POST.get('date_started', ''), '%Y-%m-%d').date()
            except (ValueError, TypeError):
                entry.date_started = None
            try:
                entry.date_ended = datetime.strptime(request.POST.get('date_ended', ''), '%Y-%m-%d').date()
            except (ValueError, TypeError):
                entry.date_ended = today

            # TERM / MONTH / WEEK — auto-computed from the ended date (official format)
            term, month, week = _term_month_week(entry.date_ended)
            entry.term = request.POST.get('term', '').strip() or term
            entry.month = month
            entry.week = week

            entry.teacher_comment = request.POST.get('teacher_comment', '').strip()
            entry.teacher_name = request.POST.get('teacher_name', '').strip() or teacher.full_name
            entry.hod_comment = request.POST.get('hod_comment', '').strip()
            entry.hod_name = request.POST.get('hod_name', '').strip()
            entry.head_comment = request.POST.get('head_comment', '').strip()
            entry.head_name = request.POST.get('head_name', '').strip()

            if not entry.main_topic:
                messages.error(request, "Tafadhali andika Mada Kuu (Main Topic) kwanza.")
                return render(request, 'curriculum/logbook_tlm.html',
                              _tlm_logbook_context(teacher, today, edit_entry=entry))

            entry.save()
            # Invalidate cached counts so the success panel shows fresh numbers
            cache.delete(f'curriculum_logbook_counts_{teacher.id}')
            messages.success(request, "✅ Topic imehifadhiwa kwenye Subject Log-Book! Pakua PDF hapo chini.")
            # Re-render the SAME page with a success panel + PDF buttons right there
            return render(request, 'curriculum/logbook_tlm.html',
                          _tlm_logbook_context(teacher, today, just_submitted=True, just_entry=entry))

        return render(request, 'curriculum/logbook_tlm.html',
                      _tlm_logbook_context(teacher, today, edit_entry=edit_entry))

    # ── AUTHENTICATED IMS STUDENT FLOW (fallback) ──
    if not request.user.is_authenticated or not _is_curriculum_user(request.user):
        return redirect(f"{reverse('login')}?next={reverse('curriculum:submit_logbook')}")

    student = get_or_create_student_profile(request.user)

    if today.weekday() >= 5:
        messages.info(request, "Hakuna kazi ya uwanjani wikendi. Rudi tena Jumatatu.")
        # Redirect to a terminal page (avoid self-redirect loop)
        return redirect(reverse('curriculum:landing'))

    if not student.selected_school:
        messages.error(request, "Lazima uchague shule kabla ya kujaza logbook.")
        return redirect(reverse('curriculum:landing'))

    school = student.selected_school
    logbook_entry = _cached_today_logbook(student, school, today)

    if request.method == 'POST':
        if logbook_entry is None:
            logbook_entry, _ = LogbookEntry.objects.get_or_create(
                student=student, date=today,
                defaults={'school': school, 'morning_check_in': timezone.now()}
            )
            _invalidate_today_logbook(student, today)

        form = LogbookForm(request.POST, instance=logbook_entry)

        if form.is_valid():
            entry = form.save(commit=False)
            try:
                entry.lessons_data = json.loads(request.POST.get('lessons_data', '[]'))
            except (ValueError, TypeError):
                entry.lessons_data = []

            entry.is_location_verified = True
            entry.save()
            _invalidate_today_logbook(student, today)
            messages.success(request, "✅ Logbook imesajiliwa kikamilifu! Pakua PDF hapa chini.")

            # Re-render the SAME page with PDF buttons right there
            return render(request, 'curriculum/logbook.html', {
                'form': form, 'student': student, 'logbook_entry': entry,
                'today': today, 'today_name': days_swahili.get(today.weekday(), 'Leo'),
                'today_name_en': days_english.get(today.weekday(), 'Today'),
                'school': school, 'subjects': _cached_subjects(student),
                'teacher': None,
                'preferred_language': 'auto',
                'tlm_teacher_name': student.full_name,
                'tlm_school_name': school.name if school else '',
                'tlm_subject_name': '',
                'tlm_class_name': '',
                'just_submitted': True,
                'recent_entries': [],
                'week_entries_count': 0,
                'month_entries_count': 0,
                'total_entries_count': 0,
            })
        else:
            messages.error(request, "Tafadhali kagua makosa yaliyomo kwenye fomu.")
    else:
        form = LogbookForm(instance=logbook_entry)

    subjects = _cached_subjects(student)

    return render(request, 'curriculum/logbook.html', {
        'form': form, 'student': student, 'logbook_entry': logbook_entry,
        'today': today, 'today_name': days_swahili.get(today.weekday(), 'Leo'),
        'today_name_en': days_english.get(today.weekday(), 'Today'),
        'school': school, 'subjects': subjects,
        'teacher': None,
        'preferred_language': 'auto',
        'tlm_teacher_name': student.full_name,
        'tlm_school_name': school.name if school else '',
        'tlm_subject_name': '',
        'tlm_class_name': '',
        'just_submitted': False,
        'recent_entries': [],
        'week_entries_count': 0,
        'month_entries_count': 0,
        'total_entries_count': 0,
    })


def logbook_history(request):
    """View logbook history.
    ONE-PAGE experience: TLM teachers are redirected to the single logbook page,
    which shows the form + PDF buttons + mini history together.
    Authenticated IMS users keep the full history page as a fallback."""
    teacher = get_tlm_teacher(request)

    # ── TLM TEACHER FLOW → redirect to the single logbook page ──
    if teacher:
        return redirect(reverse('curriculum:submit_logbook'))

    week_filter = request.GET.get('week')
    month_filter = request.GET.get('month')

    # ── IMS STUDENT FLOW (fallback) ──
    if not request.user.is_authenticated or not _is_curriculum_user(request.user):
        return redirect(f"{reverse('login')}?next={reverse('curriculum:logbook_history')}")

    student = get_or_create_student_profile(request.user)
    entries = LogbookEntry.objects.filter(student=student).select_related('subject_taught', 'school')
    owner_name = student.full_name
    is_tlm = False

    if week_filter:
        try:
            year, week = map(int, week_filter.split('-W'))
            start_date = datetime.strptime(f'{year}-W{week}-1', "%Y-W%W-%w").date()
            entries = entries.filter(date__range=[start_date, start_date + timedelta(days=6)])
        except ValueError:
            messages.error(request, "Tarehe ya wiki si sahihi.")

    elif month_filter:
        try:
            year, month = map(int, month_filter.split('-'))
            entries = entries.filter(date__year=year, date__month=month)
        except ValueError:
            messages.error(request, "Tarehe ya mwezi si sahihi.")

    else:
        today = timezone.now().date()
        start_of_week = today - timedelta(days=today.weekday())
        entries = entries.filter(date__range=[start_of_week, start_of_week + timedelta(days=4)])

    return render(request, 'curriculum/logbook_history.html', {
        'entries': entries.order_by('-date'), 'student': None,
        'teacher': teacher, 'owner_name': owner_name, 'is_tlm': is_tlm,
    })


def _build_subject_logbook_pdf(entries, teacher, period_label, today, single_entry=None):
    """Build the OFFICIAL Tanzanian Subject Log-Book PDF (TAMISEMI format).

    One ROW PER TOPIC with the official columns:
      S/N | TERM | MONTH | WEEK | MAIN TOPIC | SUBTOPIC | DATE STARTED |
      DATE ENDED | TEACHER COMMENT & SIGN | HOD SIGN | HEAD OF SCHOOL REMARKS & SIGN
    """
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import cm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table,
                                    TableStyle, HRFlowable, PageBreak)
    from reportlab.lib import colors

    school = teacher.school
    entries = list(entries)

    # Hati 1 §1: one standard for every official PDF — black & white only.
    NAVY = colors.black
    GOLD = colors.HexColor('#000000')
    LIGHT = colors.HexColor('#F2F2F2')
    WHITE = colors.white

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=1.1 * cm,
                            rightMargin=1.1 * cm, topMargin=1.1 * cm, bottomMargin=1.1 * cm)

    styles = getSampleStyleSheet()
    s_rep = ParagraphStyle('rep', fontName='Times-Bold', fontSize=12, textColor=NAVY, alignment=1, spaceAfter=2)
    s_rep2 = ParagraphStyle('rep2', fontName='Times-Roman', fontSize=9.5, textColor=colors.black, alignment=1, spaceAfter=1)
    s_title = ParagraphStyle('title', fontName='Times-Bold', fontSize=16, textColor=NAVY, alignment=1, spaceBefore=6, spaceAfter=2)
    s_sub = ParagraphStyle('sub', fontName='Times-Italic', fontSize=9.5, textColor=colors.black, alignment=1, spaceAfter=2)
    s_head = ParagraphStyle('head', fontName='Times-Bold', fontSize=7.5, textColor=colors.black, leading=9, alignment=1)
    s_cell = ParagraphStyle('cell', fontName='Times-Roman', fontSize=7.8, textColor=colors.black, leading=9.8)
    s_cellb = ParagraphStyle('cellb', fontName='Times-Bold', fontSize=7.8, textColor=colors.black, leading=9.8)
    s_label = ParagraphStyle('label', fontName='Times-Bold', fontSize=8.5, textColor=colors.black)
    s_body = ParagraphStyle('body', fontName='Times-Roman', fontSize=8.5, textColor=colors.black, leading=10.5)

    school_name = school.name if school else '—'
    district_name = (school.district.name if school and school.district else '—')
    current_year = _cached_active_year()
    year_label = str(current_year) if current_year else str(today.year)
    subject_name = teacher.subject.name if teacher.subject else '—'
    class_name = teacher.class_name or '—'

    story = []
    # ── Official cover (page 1 only): coat of arms + ministry header ──
    coat = _coat_of_arms_flowable(58)
    if coat is not None:
        story.append(coat)
    story.append(Paragraph("JAMHURI YA MUUNGANO WA TANZANIA", s_rep))
    story.append(Paragraph("OFISI YA RAIS — TAWALA ZA MIKOA NA SERIKALI ZA MITAA (TAMISEMI)", s_rep2))
    story.append(HRFlowable(width="100%", thickness=2, color=GOLD, spaceBefore=2, spaceAfter=3))
    story.append(Paragraph("DAFTARI LA SOMO / SUBJECT LOG-BOOK", s_title))
    story.append(Paragraph(period_label, s_sub))

    # ── School / teacher info ──
    info_rows = [
        [Paragraph('<b>Jina la Shule:</b>', s_label), Paragraph(school_name, s_body),
         Paragraph('<b>Jina la Mwalimu:</b>', s_label), Paragraph(teacher.full_name, s_body)],
        [Paragraph('<b>Somo:</b>', s_label), Paragraph(subject_name, s_body),
         Paragraph('<b>Darasa:</b>', s_label), Paragraph(class_name, s_body)],
        [Paragraph('<b>Wilaya:</b>', s_label), Paragraph(district_name, s_body),
         Paragraph('<b>Mwaka wa Masomo:</b>', s_label), Paragraph(year_label, s_body)],
        [Paragraph('<b>Tarehe ya Chapisha:</b>', s_label), Paragraph(_fmt_dmy(today), s_body),
         Paragraph('<b>Idadi ya Topics:</b>', s_label), Paragraph(str(len(entries)), s_body)],
    ]
    info_tbl = Table(info_rows, colWidths=[3.3 * cm, 6.3 * cm, 3.6 * cm, 6.3 * cm])
    info_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT),
        ('BOX', (0, 0), (-1, -1), 0.6, NAVY),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(info_tbl)
    story.append(PageBreak())

    # ── Official 11-column subject log-book table ──
    headers = ['S/N', 'TERM', 'MONTH', 'WEEK', 'MAIN TOPIC', 'SUBTOPIC',
               'DATE STARTED', 'DATE ENDED', 'TEACHER COMMENT & SIGN',
               'HEAD OF DEPT SIGN', 'HEAD OF SCHOOL REMARKS & SIGN']
    data = [[Paragraph(h, s_head) for h in headers]]

    dot_line = '.<br/>' * 3 + '&nbsp;&nbsp;(Sahihi)................'  # signature line
    for i, e in enumerate(entries, 1):
        teacher_sign = f"{e.teacher_comment or '—'}<br/><br/>{dot_line}<br/><b>{e.teacher_name or ''}</b>"
        hod_sign = f"{e.hod_comment or ''}<br/><br/>{dot_line}<br/><b>{e.hod_name or ''}</b>"
        head_sign = f"{e.head_comment or ''}<br/><br/>{dot_line}<br/><b>{e.head_name or ''}</b>"
        data.append([
            Paragraph(str(i), s_cellb),
            Paragraph(e.term or '—', s_cell),
            Paragraph(e.month or '—', s_cell),
            Paragraph(e.week or '—', s_cell),
            Paragraph(e.main_topic or '—', s_cellb),
            Paragraph(e.subtopic or '—', s_cell),
            Paragraph(e.date_started.strftime('%d/%m/%Y') if e.date_started else '—', s_cell),
            Paragraph(e.date_ended.strftime('%d/%m/%Y') if e.date_ended else '—', s_cell),
            Paragraph(teacher_sign, s_cell),
            Paragraph(hod_sign, s_cell),
            Paragraph(head_sign, s_cell),
        ])

    if len(data) == 1:
        data.append([Paragraph('—', s_cell) for _ in headers])

    col_widths = [0.9 * cm, 1.4 * cm, 2.0 * cm, 1.6 * cm, 4.2 * cm, 3.6 * cm,
                  2.0 * cm, 2.0 * cm, 3.6 * cm, 2.8 * cm, 3.0 * cm]
    main_tbl = Table(data, colWidths=col_widths, repeatRows=1)
    main_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), LIGHT),
        ('BOX', (0, 0), (-1, -1), 0.6, NAVY),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#B8C2D0')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ('ALIGN', (1, 1), (7, -1), 'CENTER'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [WHITE, LIGHT]),
        ('PADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(main_tbl)

    if single_entry:
        # Per-topic page: extra space for physical signatures at the bottom
        story.append(Spacer(1, 14))
        sig_rows = [
            [Paragraph('<b>Sahihi ya Mwalimu wa Somo:</b>', s_label), '', '', ''],
            [Paragraph('<b>Jina:</b>', s_label), Paragraph(single_entry.teacher_name or '', s_body),
             Paragraph('<b>Tarehe:</b>', s_label), Paragraph(single_entry.date_ended.strftime('%d/%m/%Y') if single_entry.date_ended else '', s_body)],
        ]
        sig_tbl = Table(sig_rows, colWidths=[4.5 * cm, 4.5 * cm, 2.5 * cm, 4.0 * cm])
        sig_tbl.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.6, NAVY),
            ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
            ('SPAN', (0, 0), (-1, 0)),
            ('BACKGROUND', (0, 0), (-1, 0), LIGHT),
            ('PADDING', (0, 0), (-1, -1), 5),
        ]))
        story.append(sig_tbl)

    def _cover_frame(canvas, doc_):
        """Thin black frame on the cover page, like the official documents."""
        canvas.saveState()
        canvas.setLineWidth(1.2)
        canvas.rect(1.0 * cm, 1.0 * cm, doc_.pagesize[0] - 2.0 * cm,
                    doc_.pagesize[1] - 2.0 * cm)
        canvas.restoreState()

    _build_with_page_numbers(doc, story, on_first=_cover_frame)
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    return response


def download_topic_logbook_pdf(request, entry_id):
    """Download the OFFICIAL Subject Log-Book page for ONE completed topic.
    Teacher downloads this per topic right after filling it."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        if not request.user.is_authenticated or not _is_curriculum_user(request.user):
            return redirect(f"{reverse('login')}?next={reverse('curriculum:submit_logbook')}")
        return redirect(reverse('curriculum:submit_logbook'))

    entry = TLMTopicLogbook.objects.filter(id=entry_id, teacher=teacher).first()
    if not entry:
        messages.error(request, "Rekodi ya topic haikupatikana.")
        return redirect(reverse('curriculum:submit_logbook'))

    today = timezone.now().date()
    label = f"Topic: {entry.main_topic} — {entry.subtopic or ''} | Term {entry.term or ''} | {entry.month or ''} | {entry.week or ''}"
    response = _build_subject_logbook_pdf([entry], teacher, label, today, single_entry=entry)
    response['Content-Disposition'] = f'attachment; filename="logbook_topic_{entry.id}.pdf"'
    return response


def download_logbook_pdf(request, period_type=None):
    """Download logbook as PDF — works for TLM teachers AND authenticated IMS users."""
    from reportlab.lib.units import cm
    from reportlab.lib.styles import getSampleStyleSheet

    today = timezone.now().date()
    teacher = get_tlm_teacher(request)
    period_value = period_type or 'all'

    # ── TLM TEACHER → OFFICIAL Subject Log-Book (one row per topic) ──
    if teacher:
        entries = TLMTopicLogbook.objects.filter(teacher=teacher)
        if period_value == 'today':
            entries = entries.filter(date_ended=today)
        elif period_value == 'week':
            start_of_week = today - timedelta(days=today.weekday())
            entries = entries.filter(date_ended__range=[start_of_week, start_of_week + timedelta(days=4)])
        elif period_value == 'month':
            entries = entries.filter(date_ended__year=today.year, date_ended__month=today.month)
        entries = entries.order_by('date_ended', 'main_topic')

        labels = {
            'today': f"Logbook — Leo {today}",
            'week': f"Logbook — Wiki ya {today}",
            'month': f"Logbook — Mwezi {today.month}/{today.year}",
            'all': "Logbook — Topics Zote",
        }
        label = labels.get(period_value, labels['all'])
        response = _build_subject_logbook_pdf(entries, teacher, label, today)
        filename = f"subject_logbook_{period_value}_{today}.pdf"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    # ── AUTHENTICATED IMS STUDENT (legacy daily logbook fallback) ──
    if not request.user.is_authenticated or not _is_curriculum_user(request.user):
        return redirect(f"{reverse('login')}?next={reverse('curriculum:logbook_download_options')}")

    student = get_or_create_student_profile(request.user)
    entries = LogbookEntry.objects.filter(student=student)
    owner_name = student.full_name
    owner_label = 'Jina la Mwalimu'
    school = student.selected_school

    if period_value == 'today':
        entries = entries.filter(date=today)
        filename = f"logbook_{today}.pdf"
        title = f"Logbook — {today}"
    elif period_value == 'week':
        start_of_week = today - timedelta(days=today.weekday())
        end_of_week = start_of_week + timedelta(days=4)
        entries = entries.filter(date__range=[start_of_week, end_of_week])
        filename = f"logbook_wiki_{start_of_week}.pdf"
        title = f"Logbook — Wiki {start_of_week} hadi {end_of_week}"
    elif period_value == 'month':
        start_of_month = today.replace(day=1)
        next_month = today.replace(day=28) + timedelta(days=4)
        end_of_month = next_month - timedelta(days=next_month.day)
        entries = entries.filter(date__range=[start_of_month, end_of_month])
        filename = f"logbook_mwezi_{today.year}_{today.month:02d}.pdf"
        title = f"Logbook — Mwezi {today.month}/{today.year}"
    else:
        filename = f"logbook_zote_{today}.pdf"
        title = "Logbook Zote"

    entries = entries.order_by('date')

    NAVY = colors.HexColor('#0A2B5E')
    GOLD = colors.HexColor('#C8900A')
    LIGHT = colors.HexColor('#EEF1F6')
    WHITE = colors.white

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=1.5 * cm, rightMargin=1.5 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm)

    styles = getSampleStyleSheet()
    s_title = ParagraphStyle('title', fontName='Helvetica-Bold', fontSize=14, textColor=NAVY, spaceAfter=4)
    s_sub = ParagraphStyle('sub', fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#4A5568'), spaceAfter=2)
    s_head = ParagraphStyle('head', fontName='Helvetica-Bold', fontSize=10, textColor=WHITE)
    s_label = ParagraphStyle('label', fontName='Helvetica-Bold', fontSize=8, textColor=NAVY)
    s_body = ParagraphStyle('body', fontName='Helvetica', fontSize=8, textColor=colors.HexColor('#1A1A2E'), leading=11)
    s_small = ParagraphStyle('small', fontName='Helvetica', fontSize=7.5, textColor=colors.HexColor('#4A5568'), leading=10)

    school_name = school.name if school else '—'
    district_name = (school.district.name if school and school.district else '—')
    current_year = _cached_active_year()
    year_label = str(current_year) if current_year else '—'

    story = []
    story.append(Paragraph("WIZARA YA ELIMU, SAYANSI NA TEKNOLOJIA",
                           ParagraphStyle('gov', fontName='Helvetica-Bold', fontSize=11, textColor=NAVY, alignment=1)))
    story.append(Paragraph("Mfumo wa Ufuatiliaji wa Walimu (TLM — Teaching & Learning Materials)",
                           ParagraphStyle('gov2', fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#4A5568'), alignment=1, spaceAfter=6)))
    story.append(HRFlowable(width="100%", thickness=2, color=GOLD, spaceAfter=6))
    story.append(Paragraph(title, s_title))

    info_data = [
        [Paragraph(f'<b>{owner_label}:</b>', s_label), Paragraph(owner_name, s_body),
         Paragraph('<b>Shule:</b>', s_label), Paragraph(school_name, s_body)],
        [Paragraph('<b>Wilaya:</b>', s_label), Paragraph(district_name, s_body),
         Paragraph('<b>Mwaka wa Masomo:</b>', s_label), Paragraph(year_label, s_body)],
        [Paragraph('<b>Tarehe ya Chapisha:</b>', s_label), Paragraph(_fmt_dmy(today), s_body),
         Paragraph('<b>Idadi ya Siku:</b>', s_label), Paragraph(str(entries.count()), s_body)],
    ]
    info_tbl = Table(info_data, colWidths=[3.5 * cm, 5.5 * cm, 3.5 * cm, 5.5 * cm])
    info_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), LIGHT),
        ('BOX', (0, 0), (-1, -1), 0.5, NAVY),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.append(info_tbl)
    story.append(Spacer(1, 10))

    day_names = {'Monday': 'Jumatatu', 'Tuesday': 'Jumanne', 'Wednesday': 'Jumatano',
                 'Thursday': 'Alhamisi', 'Friday': 'Ijumaa', 'Saturday': 'Jumamosi', 'Sunday': 'Jumapili'}

    for entry in entries:
        day_sw = day_names.get(entry.date.strftime('%A'), entry.date.strftime('%A'))
        gps_status = "✓ Imehakikiwa" if entry.is_location_verified else "✗ Haijahakikiwa"
        gps_color = colors.HexColor('#10B981') if entry.is_location_verified else colors.HexColor('#F59E0B')

        day_hdr = Table(
            [[Paragraph(f"{day_sw} — {entry.date}", s_head),
              Paragraph(f"GPS: {gps_status}", ParagraphStyle('gps', fontName='Helvetica-Bold', fontSize=8, textColor=gps_color))]],
            colWidths=[13 * cm, 5 * cm]
        )
        day_hdr.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), NAVY),
            ('PADDING', (0, 0), (-1, -1), 6),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ]))
        story.append(day_hdr)

        lessons = entry.lessons_data if entry.lessons_data else []
        if not lessons:
            if entry.other_activities or entry.challenges_faced:
                extra_rows = []
                if entry.other_activities:
                    extra_rows.append([Paragraph('<b>Shughuli Nyingine</b>', s_label), Paragraph(entry.other_activities, s_body)])
                if entry.challenges_faced:
                    extra_rows.append([Paragraph('<b>Changamoto</b>', s_label), Paragraph(entry.challenges_faced, s_body)])
                if extra_rows:
                    extra_tbl = Table(extra_rows, colWidths=[4 * cm, 14 * cm])
                    extra_tbl.setStyle(TableStyle([
                        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E0')),
                        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
                        ('BACKGROUND', (0, 0), (0, -1), LIGHT),
                        ('PADDING', (0, 0), (-1, -1), 4),
                        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ]))
                    story.append(extra_tbl)
            else:
                story.append(Paragraph("Hakuna data ya masomo.", s_small))
        else:
            for lesson in lessons:
                period_num = lesson.get('period', '?')
                subj = lesson.get('subject', '—')
                cls = lesson.get('class', '—')
                main_topic = lesson.get('main_topic', '—')
                activity = lesson.get('activity_type', '—')
                
                # Boys/Girls breakdown
                enrolled_b = lesson.get('enrolled_boys', lesson.get('enrolled', '—'))
                enrolled_g = lesson.get('enrolled_girls', '—')
                present_b = lesson.get('present_boys', lesson.get('present', '—'))
                present_g = lesson.get('present_girls', '—')
                methods = lesson.get('methods', '—')
                aids = lesson.get('teaching_aids', '—')
                achievements = lesson.get('achievements', '')
                challenges_p = lesson.get('challenges', '')
                subtopic = lesson.get('subtopic', '—')

                period_hdr = Table(
                    [[Paragraph(
                        f"Kipindi {period_num}  |  {subj}  |  Darasa: {cls}  |  Aina: {activity}",
                        ParagraphStyle('ph', fontName='Helvetica-Bold', fontSize=8, textColor=WHITE))]],
                    colWidths=[18 * cm]
                )
                period_hdr.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, -1), GOLD),
                    ('PADDING', (0, 0), (-1, -1), 5),
                ]))
                story.append(period_hdr)

                lesson_rows = [
                    [Paragraph('<b>Mada Kuu</b>', s_label), Paragraph(main_topic, s_body),
                     Paragraph('<b>Mada Ndogo</b>', s_label), Paragraph(subtopic, s_body)],
                    [Paragraph('<b>Mbinu</b>', s_label), Paragraph(methods, s_body),
                     Paragraph('<b>Vifaa</b>', s_label), Paragraph(aids, s_body)],
                ]
                
                # Add Boys/Girls row
                enroll_boys_str = str(enrolled_b) if enrolled_b and enrolled_b != '—' else '0'
                enroll_girls_str = str(enrolled_g) if enrolled_g and enrolled_g != '—' else '0'
                pres_boys_str = str(present_b) if present_b and present_b != '—' else '0'
                pres_girls_str = str(present_g) if present_g and present_g != '—' else '0'
                
                lesson_rows.append([
                    Paragraph('<b>Waliojisajili</b>', s_label),
                    Paragraph(f"Wavulana: {enroll_boys_str}  |  Wasichana: {enroll_girls_str}", s_body),
                    Paragraph('<b>Waliohudhuria</b>', s_label),
                    Paragraph(f"Wavulana: {pres_boys_str}  |  Wasichana: {pres_girls_str}", s_body),
                ])
                
                # Add Achievements & Challenges row if present
                if achievements or challenges_p:
                    ach_text = achievements if achievements else '—'
                    ch_text = challenges_p if challenges_p else '—'
                    lesson_rows.append([
                        Paragraph('<b>Mafanikio</b>', s_label), Paragraph(ach_text, s_body),
                        Paragraph('<b>Changamoto</b>', s_label), Paragraph(ch_text, s_body),
                    ])
                
                lesson_tbl = Table(lesson_rows, colWidths=[3.5 * cm, 5.5 * cm, 3.5 * cm, 5.5 * cm])
                lesson_tbl.setStyle(TableStyle([
                    ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E0')),
                    ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
                    ('BACKGROUND', (0, 0), (0, -1), LIGHT),
                    ('BACKGROUND', (2, 0), (2, -1), LIGHT),
                    ('PADDING', (0, 0), (-1, -1), 4),
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ]))
                story.append(lesson_tbl)

        if entry.supervisor_remarks:
            sr_tbl = Table(
                [[Paragraph('<b>Maoni ya Msimamizi</b>', s_label), Paragraph(entry.supervisor_remarks, s_body)]],
                colWidths=[4 * cm, 14 * cm]
            )
            sr_tbl.setStyle(TableStyle([
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E0')),
                ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E0')),
                ('BACKGROUND', (0, 0), (0, -1), LIGHT),
                ('PADDING', (0, 0), (-1, -1), 4),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]))
            story.append(sr_tbl)

        story.append(Spacer(1, 10))

    if not entries:
        story.append(Spacer(1, 20))
        story.append(Paragraph("Hakuna rekodi za logbook kwa kipindi kilichochaguliwa.", s_sub))

    story.append(HRFlowable(width="100%", thickness=1, color=GOLD, spaceBefore=10, spaceAfter=4))
    story.append(Paragraph("© Wizara ya Elimu, Sayansi na Teknolojia — IMS v2.1.0",
                           ParagraphStyle('footer', fontName='Helvetica', fontSize=7, textColor=colors.HexColor('#4A5568'), alignment=1)))

    _build_with_page_numbers(doc, story)
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def logbook_download_options(request):
    """ONE-PAGE experience: PDF download lives on the single logbook page.
    This route redirects TLM teachers straight there (no separate page).
    Authenticated IMS users keep the legacy download page as a fallback."""
    teacher = get_tlm_teacher(request)
    if teacher:
        return redirect(reverse('curriculum:submit_logbook'))

    if not request.user.is_authenticated or not _is_curriculum_user(request.user):
        return redirect(f"{reverse('login')}?next={reverse('curriculum:logbook_download_options')}")

    student = get_or_create_student_profile(request.user)
    total_entries = LogbookEntry.objects.filter(student=student).count()
    this_week_entries = LogbookEntry.objects.filter(
        student=student, date__gte=timezone.now().date() - timedelta(days=7)
    ).count()

    return render(request, 'curriculum/logbook_download.html', {
        'student': student, 'teacher': None, 'owner_name': student.full_name,
        'total_entries': total_entries, 'this_week_entries': this_week_entries,
    })


# =============================================================================
# API HELPERS
# =============================================================================

def get_topics_by_subject(request):
    """AJAX: Get topics (from textbooks) for a given subject and class level."""
    subject_id = request.GET.get('subject_id')
    class_level_id = request.GET.get('class_level_id')
    
    if not subject_id:
        return JsonResponse([], safe=False)
    
    subject = Subject.objects.filter(id=subject_id).first()
    if not subject:
        return JsonResponse([], safe=False)
    
    # Map subject level to textbook education_level
    if subject.level == 'primary':
        edu_level = 'primary'
    else:
        # For secondary, check class level to determine ordinary vs advanced
        if class_level_id:
            cl = ClassLevel.objects.filter(id=class_level_id).first()
            if cl:
                cl_name = cl.name.lower()
                if 'form 5' in cl_name or 'form 6' in cl_name or 'advanced' in cl_name:
                    edu_level = 'advanced'
                else:
                    edu_level = 'ordinary'
            else:
                edu_level = 'ordinary'
        else:
            edu_level = 'ordinary'
    
    textbooks = Textbook.objects.filter(
        subject=subject,
        education_level=edu_level,
        is_active=True
    ).order_by('title').values('id', 'title')
    
    topics = list(textbooks)
    
    # If no textbooks found, return empty list
    return JsonResponse(topics, safe=False)


def get_classes_by_level(request):
    """AJAX: Get classes for a given education level (cached — static data)."""
    level_id = request.GET.get('level_id')
    if not level_id:
        return JsonResponse([], safe=False)
    try:
        level_id = int(level_id)
    except (TypeError, ValueError):
        return JsonResponse([], safe=False)
    classes = _cached_level_classes().get(level_id, [])
    return JsonResponse(classes, safe=False)


def get_subjects_by_level(request):
    """AJAX: Get subjects for a given education level (cached — static data).
    Primary School → primary subjects
    Ordinary/Advanced Level → secondary subjects
    """
    level_id = request.GET.get('level_id')
    if not level_id:
        return JsonResponse([], safe=False)
    try:
        level_id = int(level_id)
    except (TypeError, ValueError):
        return JsonResponse([], safe=False)
    levels = _cached_education_levels()
    level = next((l for l in levels if l.id == level_id), None)
    if not level:
        return JsonResponse([], safe=False)
    subs = _cached_subjects_by_level()
    if 'primary' in level.name.lower():
        return JsonResponse(subs['primary'], safe=False)
    elif 'advanced' in level.name.lower():
        return JsonResponse(subs['advanced'], safe=False)
    elif 'technical' in level.name.lower() or 'veta' in level.name.lower():
        return JsonResponse(subs['technical'], safe=False)
    else:
        return JsonResponse(subs['secondary'], safe=False)


def get_topics_ai(request):
    """
    AJAX: Use AI to generate a list of topics for a given subject and class level.
    Returns a JSON array of topic strings.
    """
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)

    subject_id = request.GET.get('subject_id')
    class_name = request.GET.get('class_name', '')
    education_level = request.GET.get('education_level', '')

    if not subject_id:
        return JsonResponse({'success': False, 'error': 'subject_id inahitajika'}, status=400)

    subject = Subject.objects.filter(id=subject_id).first()
    if not subject:
        return JsonResponse({'success': False, 'error': 'Somo halipatikani'}, status=404)

    # ── Determine language based on school level (Primary vs Secondary) ──
    _is_primary = ('primary' in education_level.lower())
    _subject_lower = subject.name.lower()

    if _is_primary:
        if _subject_lower in ('english', 'english language'):
            language_rule = (
                f"LUGHA: Hii ni SHULE YA MSINGI na somo ni ENGLISH. "
                f"Topics ZOTE zirejeshwe kwa KIINGEREZA (English). "
                f"Kwa mfano: 'Parts of Speech', 'Tenses', 'Comprehension', 'Nouns', 'Verbs', 'Reading', 'Writing' n.k."
            )
        else:
            language_rule = (
                f"LUGHA: Hii ni SHULE YA MSINGI. Somo la {subject.name} linafundishwa kwa KISWAHILI. "
                f"Topics ZOTE lazima zirejeshwe kwa KISWAHILI. "
                f"Hata kama jina la somo ni Kiingereza (kama Science, Geography, civics), "
                f"topics zake kwa shule ya msingi lazima ziwe kwa KISWAHILI. "
                f"Kwa mfano: "
                f"- Sayansi (Science) → 'Viumbe Hai', 'Mwili na Afya', 'Mimea', 'Wanyama', 'Hali ya Hewa' n.k. "
                f"- Hisabati → 'Namba', 'Jiometri', 'Aljebra', 'Vipimo', 'Takwimu' n.k. "
                f"- Maarifa ya Jamii → 'Familia', 'Jamii', 'Uchumi', 'Utamaduni' n.k. "
                f"- Uraia na Maadili → 'Haki za Binadamu', 'Majukumu', 'Maadili' n.k. "
                f"- Mwili na Afya → 'Mwili wa Binadamu', 'Lishe', 'Afya na Usafi' n.k. "
                f"USIANDIKE topics kwa Kiingereza isipokuwa kwa somo la English pekee."
            )
    else:
        # Secondary / Advanced level
        if _subject_lower in ('kiswahili', 'swahili'):
            language_rule = (
                f"LUGHA: Hii ni SHULE YA SEKONDARI na somo ni Kiswahili. "
                f"Topics ZOTE zirejeshwe kwa KISWAHILI. "
                f"Kwa mfano: 'Fasihi Simulizi', 'Uchambuzi wa Riwaya', 'Matumizi ya Lugha' n.k."
            )
        else:
            language_rule = (
                f"LUGHA: Hii ni SHULE YA SEKONDARI. "
                f"Somo la {subject.name} linafundishwa kwa KIINGEREZA (isipokuwa Kiswahili). "
                f"Topics ZOTE zirejeshwe kwa KIINGEREZA. "
                f"Kwa mfano: 'Living Things', 'Matter', 'Energy', 'Algebra', 'Trigonometry', 'Cell Biology' n.k."
            )

    prompt = (
            f"Wewe ni mtaalamu wa mtaala wa Tanzania (TIE/SEQUIP). "
            f"Orodhesha mada kuu (topics) za somo la {subject.name} kwa darasa la {class_name} "
            f"katika ngazi ya {education_level} kwa mujibu wa mtaala wa TIE Tanzania. "
            f"\n\n"
            f"!!! HII NI MUHIMU SANA: TOPICS LAZIMA ZIWE ZA DARASA LA {class_name} PEKEE. "
            f"USIORODHESHE topics za darasa jingine! Kwa mfano: "
            f"- Kama ni Form 2 → orodhesha topics za Form 2 PEKEE (sio Form 1, sio Form 3, sio Form 4) "
            f"- Kama ni Form 1 → orodhesha topics za Form 1 PEKEE "
            f"- Kama ni Form 3 → orodhesha topics za Form 3 PEKEE "
            f"- Kama ni Form 4 → orodhesha topics za Form 4 PEKEE \n\n"
            f"MAKOSI: Topics lazima zilingane hasa na zile za vitabu vya TIE kwa darasa la {class_name}. "
            f"KAGUA: Hakikisha kila topic uliyoorodhesha ni ya {class_name} kulingana na silabasi ya TIE. "
            f"USIORODHESHE topic zozote za Form 1, Form 3, au Form 4 kama unataka topics za Form 2. \n"
            f"{language_rule}"
            f"\n"
            f"Rudisha TU JSON array ya string: [\"Topic 1\", \"Topic 2\", ...]. "
            f"USIANDIKE chochote kingine — JSON pekee."
        )

    try:
        response = client.models.generate_content(model=model_name, contents=prompt)
        text = response.text.strip()
        # Strip markdown code fences if present
        text = re.sub(r'```(?:json)?', '', text).strip()
        topics = json.loads(text)
        if isinstance(topics, list):
            return JsonResponse({'success': True, 'topics': topics})
        return JsonResponse({'success': True, 'topics': []})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


def get_subtopics_ai(request):
    """
    AJAX: Use AI to generate subtopics for a given subject, class level, and topic.
    Returns a JSON array of subtopic strings.
    """
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)

    subject_id = request.GET.get('subject_id')
    topic = request.GET.get('topic', '')
    class_name = request.GET.get('class_name', '')
    education_level = request.GET.get('education_level', '')

    if not subject_id or not topic:
        return JsonResponse({'success': False, 'error': 'subject_id na topic vinahitajika'}, status=400)

    subject = Subject.objects.filter(id=subject_id).first()
    if not subject:
        return JsonResponse({'success': False, 'error': 'Somo halipatikani'}, status=404)

    # ── Determine language based on school level (Primary vs Secondary) ──
    _is_primary = ('primary' in education_level.lower())
    _subject_lower = subject.name.lower()

    if _is_primary:
        if _subject_lower in ('english', 'english language'):
            language_rule = (
                f"LUGHA: Hii ni SHULE YA MSINGI na somo ni ENGLISH. "
                f"Subtopics ZOTE zirejeshwe kwa KIINGEREZA (English). "
                f"Kwa mfano: 'Nouns', 'Verbs', 'Pronouns', 'Present Tense', 'Past Tense', 'Comprehension' n.k."
            )
        else:
            language_rule = (
                f"LUGHA: Hii ni SHULE YA MSINGI. Somo la {subject.name} linafundishwa kwa KISWAHILI. "
                f"Subtopics ZOTE lazima zirejeshwe kwa KISWAHILI. "
                f"Hata kama jina la somo ni Kiingereza (kama Science, Geography, Civics), "
                f"subtopics zake kwa shule ya msingi lazima ziwe kwa KISWAHILI. "
                f"Kwa mfano: "
                f"- Sayansi (Science) → 'Viumbe Hai', 'Mimea', 'Wanyama', 'Mfumo wa Mwili' n.k. "
                f"- Hisabati → 'Namba Asilia', 'Sehemu', 'Desimali', 'Mizani', 'Ulinganifu' n.k. "
                f"- Maarifa ya Jamii → 'Familia yangu', 'Jamii yetu', 'Shughuli za Kiuchumi' n.k. "
                f"- Uraia na Maadili → 'Haki na Wajibu', 'Maadili ya Kiislamu/Kikristo', 'Usalama Barabarani' n.k. "
                f"USIANDIKE subtopics kwa Kiingereza isipokuwa kwa somo la English pekee."
            )
    else:
        # Secondary / Advanced level
        if _subject_lower in ('kiswahili', 'swahili'):
            language_rule = (
                f"LUGHA: Hii ni SHULE YA SEKONDARI na somo ni Kiswahili. "
                f"Subtopics ZOTE zirejeshwe kwa KISWAHILI. "
                f"Kwa mfano: 'Tamthilia', 'Ushairi', 'Insha', 'Sarufi', 'Matumizi ya Lugha' n.k."
            )
        else:
            language_rule = (
                f"LUGHA: Hii ni SHULE YA SEKONDARI. "
                f"Somo la {subject.name} linafundishwa kwa KIINGEREZA (isipokuwa Kiswahili). "
                f"Subtopics ZOTE zirejeshwe kwa KIINGEREZA. "
                f"Kwa mfano: 'Cell Division', 'Quadratic Equations', 'Chemical Bonding', 'Market Structure' n.k."
            )

    prompt = (
            f"Wewe ni mtaalamu wa mtaala wa Tanzania (TIE/SEQUIP). "
            f"Orodhesha mada ndogo (subtopics) za somo la {subject.name}, kwa mada kuu '{topic}', "
            f"kwa darasa la {class_name} ({education_level}) kwa mujibu wa mtaala wa TIE Tanzania. "
            f"\n\n"
            f"!!! HII NI MUHIMU SANA: SUBTOPICS LAZIMA ZIWE ZA DARASA LA {class_name} PEKEE. "
            f"USIORODHESHE subtopics za darasa jingine! Kama mada kuu '{topic}' inapatikana kwa darasa zaidi ya moja, "
            f"chagua subtopics za {class_name} PEKEE, sio za darasa lingine. \n\n"
            f"MAKOSI: Subtopics lazima zilingane na zile za vitabu vya TIE kwa darasa la {class_name}. "
            f"KAGUA mara mbili: Hakikisha subtopics zote ni za {class_name} kulingana na silabasi ya TIE. "
            f"{language_rule}"
            f"\n"
            f"Rudisha TU JSON array ya string: [\"Subtopic 1\", \"Subtopic 2\", ...]. "
            f"Kama hakuna subtopics, rudisha [] (array tupu). "
            f"USIANDIKE chochote kingine — JSON pekee."
        )

    try:
        response = client.models.generate_content(model=model_name, contents=prompt)
        text = response.text.strip()
        text = re.sub(r'```(?:json)?', '', text).strip()
        subtopics = json.loads(text)
        if isinstance(subtopics, list):
            return JsonResponse({'success': True, 'subtopics': subtopics})
        return JsonResponse({'success': True, 'subtopics': []})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


def get_textbooks_by_level(request):
    """AJAX: Get textbooks/references for a given education level."""
    level_id = request.GET.get('level_id')
    if not level_id:
        return JsonResponse([], safe=False)
    level = EducationLevel.objects.filter(id=level_id).first()
    if not level:
        return JsonResponse([], safe=False)
    level_name = level.name.lower()
    level_map = {'primary': 'primary', 'ordinary': 'ordinary', 'advanced': 'advanced', 'technical': 'technical'}
    mapped = 'primary'
    for k, v in level_map.items():
        if k in level_name:
            mapped = v
            break
    textbooks = Textbook.objects.filter(education_level=mapped, is_active=True).order_by('title')
    return JsonResponse([{'id': t.id, 'title': t.title, 'publisher': t.publisher} for t in textbooks], safe=False)


# =============================================================================
# AJAX: Search schools (autocomplete)
# =============================================================================

def ajax_search_schools(request):
    """
    AJAX: Search schools by name (for autocomplete on registration).
    Returns JSON array of matching schools with id, name, level, district__name.
    """
    q = request.GET.get('q', '').strip()
    district_id = request.GET.get('district_id', '')
    if len(q) < 2 and not district_id:
        return JsonResponse([], safe=False)
    
    schools = School.objects.all()
    if q and len(q) >= 2:
        schools = schools.filter(name__icontains=q)
    if district_id:
        schools = schools.filter(district_id=district_id)
    
    schools = schools.select_related('district').order_by('name')[:30]
    return JsonResponse([{
        'id': s.id,
        'name': s.name,
        'level': s.level,
        'district_name': s.district.name,
    } for s in schools], safe=False)


# =============================================================================
# AJAX: Submit update comment/feedback
# =============================================================================

@require_POST
def ajax_submit_update_comment(request):
    """Submit a comment/feedback about system updates from teachers."""
    try:
        data = json.loads(request.body)
        message = data.get('message', '').strip()
        teacher_name = data.get('teacher_name', '').strip()
        
        if not message:
            return JsonResponse({'success': False, 'error': 'Tafadhali andika maoni yako.'}, status=400)
        if not teacher_name:
            return JsonResponse({'success': False, 'error': 'Tafadhali ingiza jina lako.'}, status=400)
        
        teacher = get_tlm_teacher(request)
        teacher_school_name = teacher.school.name if teacher and teacher.school else ''
        
        testimonial = Testimonial.objects.create(
            teacher=teacher,
            teacher_name=teacher_name,
            school_name=teacher_school_name,
            message=message,
            is_approved=True,
        )
        
        return JsonResponse({'success': True, 'id': testimonial.id})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


# =============================================================================
# LESSON NOTES — standalone teacher notes
# =============================================================================

def lesson_notes_view(request):
    """
    Lesson Notes page — teachers write their own reflections, methods, challenges.
    Notes are filtered by the teacher's school education level.
    Teachers only see notes from their own level (primary/ordinary/advanced).
    Shows live statistics + "Imetengenezwa Leo" badges.
    """
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:lesson_notes')}")
    
    school_level = teacher.school.level if teacher and teacher.school else ''
    
    # Determine the teacher's education level for filtering
    teacher_edu_level = 'ordinary'
    if school_level:
        sl = school_level.lower()
        if 'primary' in sl:
            teacher_edu_level = 'primary'
        elif 'advanced' in sl or 'a level' in sl or 'secondary' in sl:
            # For advanced level, we still show both ordinary and advanced
            # But check if specifically advanced
            if 'advanced' in sl or 'a level' in sl:
                teacher_edu_level = 'advanced'
        # Default stays 'ordinary'
    
    # Get notes for this teacher, filtered by education level
    notes = LessonNote.objects.filter(
        teacher=teacher,
        education_level=teacher_edu_level,
    ).order_by('-created_at')[:50]

    # ── LIVE STATISTICS ──
    today = timezone.now().date()
    week_ago = today - timedelta(days=7)
    month_start = today.replace(day=1)

    notes_qs = LessonNote.objects.filter(teacher=teacher, education_level=teacher_edu_level)
    total_notes = notes_qs.count()
    notes_today = notes_qs.filter(created_at__date=today).count()
    notes_this_week = notes_qs.filter(created_at__date__gte=week_ago).count()
    notes_this_month = notes_qs.filter(created_at__date__gte=month_start).count()

    from django.db.models import Count as _Count
    notes_by_subject = list(
        notes_qs.exclude(subject='').values('subject').annotate(count=_Count('id'))
        .order_by('-count')[:6]
    )
    notes_by_class = list(
        notes_qs.exclude(class_name='').values('class_name').annotate(count=_Count('id'))
        .order_by('-count')[:6]
    )
    
    # Subjects for dropdown
    subjects = Subject.objects.all().order_by('name')
    education_levels = EducationLevel.objects.all().order_by('order')
    
    # Get saved lesson plans for quick reference
    saved_lessons = LessonPlan.objects.filter(
        teacher_name=teacher.full_name,
        school=teacher.school,
    ).order_by('-created_at')[:10]
    
    return render(request, 'curriculum/lesson_notes.html', {
        'teacher': teacher,
        'school_level': school_level,
        'teacher_edu_level': teacher_edu_level,
        'notes': notes,
        'subjects': subjects,
        'education_levels': education_levels,
        'saved_lessons': saved_lessons,
        'teacher_name': teacher.full_name if teacher else '',
        'teacher_school_name': teacher.school.name if teacher and teacher.school else '',
        'teacher_subject_name': teacher.subject.name if teacher and teacher.subject else '',
        'teacher_class_name': teacher.class_name if teacher else '',
        # Statistics
        'today': today,
        'total_notes': total_notes,
        'notes_today': notes_today,
        'notes_this_week': notes_this_week,
        'notes_this_month': notes_this_month,
        'notes_by_subject': notes_by_subject,
        'notes_by_class': notes_by_class,
    })


@require_POST
def ajax_save_lesson_note(request):
    """AJAX: Save a new lesson note or update existing one."""
    try:
        data = json.loads(request.body)
        teacher = get_tlm_teacher(request)
        if not teacher:
            return JsonResponse({'success': False, 'error': 'Tafadhali jisajili kwanza.'}, status=401)
        
        note_id = data.get('note_id')
        content = data.get('content', '').strip()
        subject = data.get('subject', '').strip()
        class_name = data.get('class_name', '').strip()
        topic = data.get('topic', '').strip()
        education_level = data.get('education_level', '').strip()
        
        if not content:
            return JsonResponse({'success': False, 'error': 'Tafadhali andika maelezo ya somo.'}, status=400)
        
        school = teacher.school if teacher.school else None
        
        if note_id:
            # Update existing note
            note = get_object_or_404(LessonNote, id=note_id, teacher=teacher)
            note.content = content
            note.subject = subject
            note.class_name = class_name
            note.topic = topic
            note.education_level = education_level
            note.save()
        else:
            # Create new note
            note = LessonNote.objects.create(
                teacher=teacher,
                teacher_name=teacher.full_name,
                school=school,
                school_name=school.name if school else '',
                education_level=education_level or 'ordinary',
                class_name=class_name,
                subject=subject,
                topic=topic,
                content=content,
            )
        
        return JsonResponse({'success': True, 'note_id': note.id, 'created': note.created_at.isoformat()})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


def ajax_get_lesson_note(request, note_id):
    """AJAX: Get a single lesson note for editing."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Una hitaji kujiandikisha.'}, status=401)
    try:
        note = LessonNote.objects.get(id=note_id, teacher=teacher)
        return JsonResponse({
            'success': True,
            'note': {
                'id': note.id,
                'content': note.content,
                'subject': note.subject,
                'class_name': note.class_name,
                'topic': note.topic,
                'education_level': note.education_level,
                'created_at': note.created_at.strftime('%d %b %Y, %H:%M'),
            }
        })
    except LessonNote.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Note haipatikani.'}, status=404)


# =============================================================================
# AJAX: Generate Lesson Notes from a saved Lesson Plan (AI-powered)
# =============================================================================

@require_POST
def ajax_generate_lesson_note_from_lp(request):
    """Generate lesson notes (reflection + quiz) from a saved lesson plan."""
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)
    
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)
    
    try:
        data = json.loads(request.body)
        lp_id = data.get('lesson_plan_id')
        
        if not lp_id:
            return JsonResponse({'success': False, 'error': 'Lesson Plan ID inahitajika'}, status=400)
        
        lp = LessonPlan.objects.get(id=lp_id)

        force_regenerate = bool(data.get('force_regenerate', False))
        if not force_regenerate:
            try:
                import hashlib as _hl
                _cache_key = 'ln:' + _hl.md5(str(lp_id).encode()).hexdigest()
                _cached = cache.get(_cache_key)
                if _cached and isinstance(_cached, dict) and _cached.get('note_data'):
                    return JsonResponse({
                        'success': True,
                        'note_id': _cached.get('note_id'),
                        'note_data': _cached['note_data'],
                        'note_html': _cached.get('note_html', ''),
                        'lang': _cached.get('lang', 'en'),
                        'cached': True,
                    })
            except Exception as _ce:
                logger.warning(f"[LessonNote] cache lookup failed: {_ce}")

        # Determine language based on school level + subject
        school_name = teacher.school.name if teacher.school else ''
        school_level = teacher.school.level if teacher.school else ''
        subject_name = lp.subject.name if lp.subject else lp.topic

        # KANUNI YA LUGHA: Primary -> Kiswahili (isipokuwa English);
        # O-Level / A-Level -> English (isipokuwa Kiswahili)
        sw = _is_kiswahili_mode('auto', subject_name, school_level)
        lang_instruction = ("Write ALL content in KISWAHILI (Swahili) except technical terms."
                             if sw else "Write ALL content in ENGLISH.")

        # lp.education_level huwa 'primary'/'ordinary'/'advanced' (choices),
        # lakini tunaheshimu pia display labels ('Primary School', n.k.)
        ed_level = ({
            'primary': 'primary', 'primary school': 'primary',
            'ordinary': 'ordinary', 'ordinary level': 'ordinary', 'o-level': 'ordinary',
            'advanced': 'advanced', 'advanced level': 'advanced', 'a-level': 'advanced',
        }).get((lp.education_level or '').strip().lower(), 'ordinary')

        # KITABU KAMA CHANZO: tugue maandishi ya kitabu/notes halisi inayolingana
        # na somo+darasa (Maktaba/uploads) ili AI itumie chanzo halisi, si akili tu
        ref_title, ref_text = _gather_reference_text(
            subject_name, lp.class_name, ed_level, lp.topic, lp.subtopic or '')
        ref_block = ''
        if ref_text:
            ref_block = f"""SOURCE MATERIAL — EXCERPT FROM "{ref_title}" (kitabu/notes halisi za kisomo hiki):
<excerpt>
{ref_text}
</excerpt>
Use this source as your PRIMARY teaching reference: follow its syllabus coverage, definitions, notation and worked examples for this topic. Rewrite everything in your own teacher voice — do NOT copy passages word-for-word.

"""
        
        prompt = f"""You are Mwalimu — a Tanzanian teacher with 15+ years in the classroom. Right now you are in the staffroom after teaching this lesson, writing your OWN notes in your exercise book, BY HAND, the way you always do — full reflections, what you taught, how it went, and the actual content you put on the board.

HOW A REAL TEACHER'S HANDWRITTEN NOTES LOOK:
- Flowing paragraphs as if thinking aloud on paper — NOT corporate bullet spam.
- FULL SUBSTANCE ("nyamanyama"): real definitions, real numbers in calculations, real Tanzanian examples (Kariakoo, maziwa ya Tanga, NMB/CRDB, Kilimanjaro, SGR, Tanesco bill), dates, names. NEVER vague filler — every sentence must TEACH something.
- Classroom truth: what students actually said, where they got it wrong ('wanafunzi wengi walidhani X — niliwatambulisha makosa'), what you'll repeat tomorrow.
- NECTA/FTNA exam reality: which questions come from this topic, how they're asked.
- Underlined key terms (write them in CAPITALS to show they'd be underlined by hand), arrows ->, notes-to-self ('Nikumbuke: kesho nilete chupa ya maji kwa demonstration').
- Natural Kiswahili/English mixing exactly as Tanzanian teachers write — follow the language instruction below for the base language.

IMPORTANT LESSON PLAN DETAILS:
Subject: {subject_name}
Class: {lp.class_name}
Topic: {lp.topic}
Subtopic: {lp.subtopic or 'N/A'}
Date: {lp.date}
Duration: {lp.duration} minutes

Main Competence: {lp.main_competence or 'N/A'}
Specific Competence: {lp.specific_competence or 'N/A'}

{ref_block}{lang_instruction}

Based on the above lesson plan, write your notes in NOTEBOOK FORMAT — so complete that another teacher could pick up your book and teach the lesson confidently.

Write in the following STRUCTURE - every section is required:

---

TOPIC NAME — LESSON NOTES (my book, {lp.date})

1. MUHTASARI / SUMMARY (3-5 long paragraphs)
Write what you actually taught, in your voice:
- Ufafanuzi kamili wa dhana kuu — with real examples and numbers on the board
- Misingi ya kinadharia — step by step as you explained it to the class
- Mifano halisi kutoka maisha ya Tanzania
- Viungo na mada nyingine ulizotaja darasani
- Maneno muhimu na istilahi — underlined (CAPITALS)
- What students struggled with and how you fixed it

Each paragraph 5-8 SENTENCES of substance.

2. NUKTA MUHIMU / KEY POINTS (at least 10)
The points you'd want students to copy into their books — each with a SHORT explanation, ordered basic to advanced.

3. MBINU ZA UFUNDISHAJI / TEACHING METHODS (what I used & what worked)
- Methods that worked BEST for THIS class
- Nyimbo / songs / michezo that helped
- Maswali ya haraka you asked in class
- Kazi za vikundi / homework given

4. TATHMINI / ASSESSMENT (5 Q&A)
5 CHALLENGING questions with COMPLETE worked answers (test understanding, application, analysis — not recall). Real numbers where applicable.

5. MWONGOZO / CONCLUSION (reflection)
- What went well, what failed
- Challenges faced
- What to do next lesson

OUTPUT as JSON with this exact structure:
{{
    "title": "Topic name - Lesson Notes",
    "summary_paragraphs": ["Long paragraph 1...", "Long paragraph 2...", "Long paragraph 3...", "Long paragraph 4...", "Long paragraph 5..."],
    "key_points": ["1. Concept - Explanation", "2. Concept - Explanation", ...],
    "teaching_methods": "Detailed description of the methods used, songs, games, what worked, what didn't...",
    "quiz": [
        {{"question": "Question 1?", "answer": "Detailed answer 1..."}},
        {{"question": "Question 2?", "answer": "Detailed answer 2..."}},
        {{"question": "Question 3?", "answer": "Detailed answer 3..."}},
        {{"question": "Question 4?", "answer": "Detailed answer 4..."}},
        {{"question": "Question 5?", "answer": "Detailed answer 5..."}}
    ],
    "conclusion": "What went well, challenges, recommendations for next lesson..."
}}

LENGTH REQUIREMENTS:
- summary_paragraphs: 5 paragraphs, each 5-8 sentences long (VERY DETAILED, real content)
- key_points: at least 10 items
- quiz: exactly 5 questions with detailed answers (2-4 sentences each)
- teaching_methods: at least 3-4 sentences
- conclusion: 3-5 sentences

FORBIDDEN (AI-speak, not teacher): 'it is important to note', 'in conclusion', 'furthermore', vague sentences without examples, emojis.

Return ONLY valid JSON. No other text."""

                # ── Generate with HIGH token budget + auto-retry on partial output ──
        # (Teachers reported notes coming out "very partial" — the long notebook
        #  prompt could exceed the model's default output limit, truncating the
        #  JSON. Request more tokens and retry once with a nudge when incomplete.)
        note_data = None
        for _attempt in range(2):
            if _attempt > 0:
                prompt += ("\n\nIMPORTANT: Your previous response was INCOMPLETE or TRUNCATED. "
                           "Produce the ENTIRE notes again — every section fully complete, "
                           "no placeholders, no '...', no empty arrays.")
            response = client.models.generate_content(
                model=model_name, contents=prompt,
                config=GenerateContentConfig(max_output_tokens=32768),
            )
            response_text = response.text

            cleaned = re.sub(r'```json\s*', '', response_text)
            cleaned = re.sub(r'```\s*', '', cleaned).strip()

            start_idx = cleaned.find('{')
            end_idx = cleaned.rfind('}')
            note_data = None
            if start_idx != -1 and end_idx != -1:
                json_str = cleaned[start_idx:end_idx + 1]
                try:
                    note_data = json.loads(json_str)
                except json.JSONDecodeError:
                    try:
                        note_data = json.loads(_sanitize_json_control_chars(json_str))
                    except json.JSONDecodeError:
                        pass

            if note_data:
                _paras = note_data.get('summary_paragraphs', []) or []
                if not _paras and note_data.get('summary'):
                    _paras = [note_data['summary']]
                _kps = note_data.get('key_points', []) or []
                _quiz = note_data.get('quiz', []) or []
                if len(_paras) >= 3 and len(_kps) >= 5 and len(_quiz) >= 3:
                    break  # complete enough
                note_data = None  # incomplete → retry once

        if note_data:
            # Save the generated content as a LessonNote
            # (ed_level ilikokwanza hapo juu — kabla ya prompt)
            
            # Format the note content - NOTEBOOK STYLE with proper formatting
            content_parts = []

            # Title — kama mwalimu anavyoandika kichwa cha ukurasa wa daftari
            title = note_data.get('title', f"Lesson Notes - {lp.topic}")
            content_parts.append(title)
            content_parts.append("-" * len(title))
            content_parts.append(f"({lp.class_name} — {subject_name}, tarehe {lp.date})")
            content_parts.append("")

            def _hd(txt):
                content_parts.append(txt)
                content_parts.append("-" * len(txt))

            # Vichwa vya sehemu — Kiswahili kwa primary/Kiswahili-mode,
            # English kwa O-Level/A-Level (isipokuwa somo la Kiswahili)
            if sw:
                _H = {1: '1. MUHTASARI', 2: '2. NUKTA MUHIMU', 3: '3. MBINU ZA UFUNDISHAJI',
                      4: '4. TATHMINI — MASWALI NA MAJIBU', 5: '5. MWONGOZO'}
                _q_lbl, _a_lbl = 'Swali', 'Jibu'
            else:
                _H = {1: '1. SUMMARY', 2: '2. KEY POINTS', 3: '3. TEACHING METHODS',
                      4: '4. ASSESSMENT — QUESTIONS & ANSWERS', 5: '5. CONCLUSION'}
                _q_lbl, _a_lbl = 'Question', 'Answer'

            # Summary paragraphs
            _hd(_H[1])
            paragraphs = note_data.get('summary_paragraphs', [])
            if not paragraphs and note_data.get('summary'):
                paragraphs = [note_data['summary']]
            for para in paragraphs:
                content_parts.append(para)
                content_parts.append("")

            # Key points
            key_points = note_data.get('key_points', [])
            if key_points:
                _hd(_H[2])
                for kp in key_points:
                    content_parts.append(f"  - {kp}")
                content_parts.append("")

            # Teaching methods
            tm = note_data.get('teaching_methods', '')
            if tm:
                _hd(_H[3])
                content_parts.append(tm)
                content_parts.append("")

            # Quiz
            quiz = note_data.get('quiz', [])
            if quiz:
                _hd(_H[4])
                for i, q in enumerate(quiz, 1):
                    content_parts.append(f"\n{_q_lbl} {i}: {q.get('question', '')}")
                    content_parts.append(f"{_a_lbl}: {q.get('answer', '')}")
                content_parts.append("")

            # Conclusion
            conclusion = note_data.get('conclusion', '')
            if conclusion:
                _hd(_H[5])
                content_parts.append(conclusion)
                content_parts.append("")
            
            note_content = '\n'.join(content_parts)
            
            note = LessonNote.objects.create(
                teacher=teacher,
                teacher_name=teacher.full_name,
                school=teacher.school if teacher.school else None,
                school_name=school_name,
                education_level=ed_level,
                class_name=lp.class_name,
                subject=subject_name,
                topic=lp.topic,
                content=note_content,
            )
            
            try:
                import hashlib as _hl
                _cache_key = 'ln:' + _hl.md5(str(lp_id).encode()).hexdigest()
                cache.set(_cache_key, {
                    'note_id': note.id,
                    'note_data': note_data,
                    'note_html': note_content,
                    'lang': 'sw' if sw else 'en',
                }, 60 * 60 * 24 * 7)
            except Exception:
                pass
            return JsonResponse({
                'success': True,
                'note_id': note.id,
                'note_data': note_data,
                'note_html': note_content,
                'lang': 'sw' if sw else 'en',
                'created': note.created_at.isoformat(),
            })
        else:
            return JsonResponse({'success': False, 'error': 'AI ilishindwa kuzalisha notes. Jaribu tena.'}, status=422)
            
    except LessonPlan.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Lesson Plan haipatikani'}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


@require_POST
def ajax_delete_lesson_note(request):
    """AJAX: Delete a lesson note."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False}, status=401)
    try:
        data = json.loads(request.body)
        note_id = data.get('note_id')
        note = LessonNote.objects.get(id=note_id, teacher=teacher)
        note.delete()
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)

# =============================================================================
# TEACHER PROFILE UPDATE — auto-save teacher's class/stream/subject/students
# =============================================================================

@require_POST
def ajax_update_teacher_profile(request):
    """
    Update the TLM teacher's profile with data from scheme/lesson plan forms.
    Ensures OLD users who registered before auto-fill fields were added
    get their class_name, stream, subject, total_boys, total_girls saved.
    """
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Haujasajiliwa. Tafadhali jisajili kwanza.'}, status=401)
    
    try:
        data = json.loads(request.body)
        changed = False
        
        class_name = data.get('class_name', '').strip()
        if class_name and teacher.class_name != class_name:
            teacher.class_name = class_name
            changed = True
        
        stream = data.get('stream', '').strip()
        if stream and teacher.stream != stream:
            teacher.stream = stream
            changed = True
        
        subject_name = data.get('subject_name', '').strip()
        if subject_name:
            subj = Subject.objects.filter(name__iexact=subject_name).first()
            if subj and teacher.subject != subj:
                teacher.subject = subj
                changed = True
        
        total_boys = data.get('total_boys')
        if total_boys:
            try:
                val = int(total_boys)
                if val > 0 and teacher.total_boys != val:
                    teacher.total_boys = val
                    changed = True
            except (ValueError, TypeError):
                pass
        
        total_girls = data.get('total_girls')
        if total_girls:
            try:
                val = int(total_girls)
                if val > 0 and teacher.total_girls != val:
                    teacher.total_girls = val
                    changed = True
            except (ValueError, TypeError):
                pass
        
        # ── Handle theme ──
        theme = data.get('theme', '').strip()
        if theme and teacher.theme != theme:
            teacher.theme = theme
            changed = True
        
        # ── Handle preferred_language ──
        preferred_language = data.get('preferred_language', '').strip()
        if preferred_language and preferred_language in ('auto', 'english', 'kiswahili') and teacher.preferred_language != preferred_language:
            teacher.preferred_language = preferred_language
            changed = True
        
        if changed:
            teacher.save(update_fields=['class_name', 'stream', 'subject', 'total_boys', 'total_girls', 'theme', 'preferred_language'])
            logger.info(f"[Profile] Updated teacher {teacher.id} ({teacher.full_name})")
            return JsonResponse({'success': True, 'updated': True, 'message': 'Profile imehifadhiwa!'})
        
        return JsonResponse({'success': True, 'updated': False, 'message': 'Hakuna mabadiliko.'})
        
    except Exception as e:
        logger.error(f"[Profile Update Error] {e}")
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


# =============================================================================
# SYLLABUS TOPICS & SUBTOPICS — Database-powered (TIE Syllabus)
# =============================================================================

def ajax_get_topics_db(request):
    """
    AJAX: Get topics from DB for a given subject and class name (cached 1 hour —
    syllabus data rarely changes). Uses the TIE syllabus data seeded via the
    seed_tie_syllabus management command.
    """
    subject_id = request.GET.get('subject_id')
    class_name = request.GET.get('class_name', '').strip()
    
    if not subject_id or not class_name:
        return JsonResponse({'success': False, 'error': 'subject_id na class_name vinahitajika'}, status=400)
    
    key = f'curriculum_topics_{subject_id}_{class_name.lower().replace(" ", "_")}'
    topics = cache.get(key)
    if topics is None:
        topics_qs = SubjectTopic.objects.filter(
            subject_id=subject_id,
            class_name__iexact=class_name
        ).order_by('order').values('id', 'name')
        
        # If no topics found, try with broader matching
        if not topics_qs.exists():
            # Try just with the form number (e.g., "1" from "Form 1")
            words = class_name.split()
            for w in words:
                if w.isdigit():
                    topics_qs = SubjectTopic.objects.filter(
                        subject_id=subject_id,
                        class_name__icontains=w
                    ).order_by('order').values('id', 'name')
                    break
        topics = list(topics_qs)
        cache.set(key, topics, _CACHE_SYLLABUS)
    
    return JsonResponse({
        'success': True,
        'topics': topics,
        'count': len(topics),
        'source': 'database'
    })


def ajax_get_subtopics_db(request):
    """
    AJAX: Get subtopics from DB for a given topic (cached 1 hour).
    """
    topic_id = request.GET.get('topic_id')
    
    if not topic_id:
        return JsonResponse({'success': False, 'error': 'topic_id inahitajika'}, status=400)
    
    subtopics = _cached_topic_subtopics(topic_id)
    
    return JsonResponse({
        'success': True,
        'subtopics': subtopics,
        'count': len(subtopics),
        'source': 'database'
    })


# =============================================================================
# DIAGNOSTIC — test AI API keys directly on Railway
# =============================================================================

def ajax_ai_diagnostic(request):
    """Test all configured AI API keys and return status. No auth required."""
    import requests as _req
    results = {}
    
    # 1. Test OpenRouter key — via BOTH OpenAI library (old) AND direct HTTP (new)
    or_key = os.environ.get("OPENROUTER_API_KEY", "") or OPENROUTER_API_KEY or ""
    if or_key:
        or_status = {}
        # 1a. Via OpenAI library (old method)
        try:
            from openai import OpenAI
            client_test = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=or_key, timeout=10)
            resp = client_test.chat.completions.create(
                model="deepseek/deepseek-chat",
                messages=[{"role": "user", "content": "Say OK"}],
                max_tokens=5,
            )
            or_status["via_openai_lib"] = "✅ OK"
        except Exception as e:
            or_status["via_openai_lib"] = f"❌ {str(e)[:100]}"
        # 1b. Via direct HTTP (new method, same as ai_utils.py)
        try:
            resp = _req.post(
                "https://openrouter.ai/api/v1/chat/completions",
                json={
                    "model": "deepseek/deepseek-chat",
                    "messages": [{"role": "user", "content": "Say OK"}],
                    "max_tokens": 5,
                },
                headers={
                    "Authorization": f"Bearer {or_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://tlm-tanzania.railway.app",
                    "X-Title": "TLM Tanzania",
                },
                timeout=15,
            )
            if resp.status_code == 200:
                or_status["via_direct_http"] = "✅ OK"
            else:
                or_status["via_direct_http"] = f"❌ HTTP {resp.status_code}: {resp.text[:100]}"
        except Exception as e:
            or_status["via_direct_http"] = f"❌ {str(e)[:100]}"
        results["openrouter"] = or_status
    else:
        results["openrouter"] = {"status": "⚠️ NOT SET"}
    
    # 2. Test Groq key
    groq_key = os.environ.get("GROQ_API_KEY", "") or GROQ_API_KEY or ""
    if groq_key:
        try:
            from groq import Groq
            client_test = Groq(api_key=groq_key)
            resp = client_test.chat.completions.create(
                model="openai/gpt-oss-20b",
                messages=[{"role": "user", "content": "Say OK"}],
                max_tokens=5,
            )
            results["groq"] = {"status": "✅ OK", "response": resp.choices[0].message.content[:50]}
        except Exception as e:
            results["groq"] = {"status": "❌ FAILED", "error": str(e)[:200]}
    else:
        results["groq"] = {"status": "⚠️ NOT SET"}
    
    # 3. Test Gemini key
    gem_key = os.environ.get("GOOGLE_API_KEY", "") or GOOGLE_API_KEY or ""
    if gem_key:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gem_key}"
            payload = {"contents": [{"parts": [{"text": "Say OK"}]}]}
            resp = _req.post(url, json=payload, timeout=10)
            if resp.status_code == 200:
                results["gemini"] = {"status": "✅ OK"}
            else:
                results["gemini"] = {"status": "❌ FAILED", "http": resp.status_code, "error": resp.text[:200]}
        except Exception as e:
            results["gemini"] = {"status": "❌ FAILED", "error": str(e)[:200]}
    else:
        results["gemini"] = {"status": "⚠️ NOT SET"}
    
    return JsonResponse({"diagnostic": results})


@csrf_exempt
def ajax_generate_all_lessons(request):
    """Generate lesson plans for ALL topics of a subject in one batch."""
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)

    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)

    try:
        data = json.loads(request.body)
        subject_name = data.get('subject', '').strip()
        class_name = data.get('class_name', '').strip()
        education_level = data.get('education_level', '')
        stream = data.get('stream', '')
        term = data.get('term', 'I')
        year = data.get('year', 2026)
        duration = int(data.get('duration', 40))
        total_boys = data.get('total_boys', '')
        total_girls = data.get('total_girls', '')
        teacher_name = data.get('teacher_name', '')
        school_name = data.get('school_name', '')

        # Get all topics for this subject from syllabus
        subj_obj = Subject.objects.filter(name__iexact=subject_name).first()
        if not subj_obj:
            return JsonResponse({'success': False, 'error': f'Somo "{subject_name}" halipatikani'}, status=404)
        
        topics = SubjectTopic.objects.filter(subject=subj_obj, class_name=class_name).order_by('order')
        
        # ── Fallback: if no syllabus topics in DB, use AI to generate a topic list ──
        topic_names = []
        if not topics:
            try:
                # Use AI to get topic names for this subject
                ai_prompt = f"List 6-10 main topics for {subject_name} {class_name} (Tanzanian TIE syllabus). Return as a comma-separated list. No numbers. No extra text."
                ai_resp = client.models.generate_content(model=model_name, contents=ai_prompt)
                ai_text = ai_resp.text.strip()
                # Parse comma-separated list
                topic_names = [t.strip() for t in ai_text.replace('\n', ',').split(',') if t.strip() and len(t.strip()) > 3]
            except Exception:
                pass
            
            if not topic_names:
                # Hardcoded fallback for common subjects
                common_topics = {
                    'mathematics': ['Numbers', 'Algebra', 'Geometry', 'Trigonometry', 'Statistics', 'Probability'],
                    'biology': ['Cell Structure', 'Classification', 'Nutrition', 'Transport', 'Respiration', 'Reproduction'],
                    'chemistry': ['Matter', 'Atomic Structure', 'Bonding', 'Chemical Reactions', 'Acids and Bases', 'Organic Chemistry'],
                    'physics': ['Mechanics', 'Heat', 'Light', 'Sound', 'Electricity', 'Magnetism'],
                    'english': ['Parts of Speech', 'Tenses', 'Comprehension', 'Composition', 'Literature', 'Vocabulary'],
                    'kiswahili': ['Sarufi', 'Ufahamu', 'Insha', 'Fasihi', 'Msamiati', 'Matumizi ya Lugha'],
                    'geography': ['Location', 'Climate', 'Population', 'Agriculture', 'Mining', 'Tourism'],
                    'history': ['Early Man', 'Development of Agriculture', 'Trade', 'Colonialism', 'Independence', 'Modern Africa'],
                }
                subject_lower = subject_name.lower()
                for key, topics_list in common_topics.items():
                    if key in subject_lower or subject_lower in key:
                        topic_names = topics_list
                        break
                if not topic_names:
                    topic_names = [f"Topic {i+1}" for i in range(6)]
            
            # Create mock topic objects with .name attribute
            class MockTopic:
                def __init__(self, name):
                    self.name = name
            topics = [MockTopic(t) for t in topic_names]
        
        full_class = f"{class_name}{stream}" if stream else class_name
        # IDDR time allocation (15% / 40% / 30% / 15%), jumla = duration
        intro_time = max(1, round(duration * 0.15))
        dev_time = max(1, round(duration * 0.40))
        design_time = max(1, round(duration * 0.30))
        real_time = max(0, duration - intro_time - dev_time - design_time)

        # Handle missing school
        school_obj = teacher.school
        if not school_obj and school_name:
            school_obj = School.objects.filter(name__iexact=school_name).first()
        if not school_obj:
            return JsonResponse({'success': False, 'error': 'Shule yako haijapatiKANA kwenye mfumo. Sasisha wasifu wako.'}, status=400)

        results = []
        errors = []

        for idx, topic in enumerate(topics):
            try:
                # Get first subtopic (only for real DB topics, skip for fallback MockTopic)
                subtopic_name = ''
                if hasattr(topic, '_meta'):
                    subtopic = TopicSubtopic.objects.filter(topic=topic).order_by('order').first()
                    subtopic_name = subtopic.name if subtopic else ''

                prompt = f"""Generate a TEACHER'S LESSON PLAN for a Tanzanian {education_level} classroom.

============================================
PRIME MINISTER'S OFFICE
REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT
TEACHER'S LESSON PLAN
============================================

School: {school_name or '[School Name]'}
Teacher's Name: {teacher_name}
Subject: {subject_name}
Form/Class: {full_class}
Date: {datetime.now().strftime("%d/%m/%Y")}

Main Topic: {topic.name}
Sub-topic: {subtopic_name or 'N/A'}

Main Competence: Numbered format from Tanzanian syllabus for {subject_name} {full_class}.
Specific Competence: The specific competence for {topic.name}.

Term: {term}, Year: {year}
Duration: {duration} minutes

Content MUST relate to Subject: {subject_name}, Class: {full_class}, Topic: "{topic.name}".

Lesson Development uses the IDDR Model (Introduction, Competence Development, Design, Realisation).
Use CBC methodologies: Brainstorming, Group discussion, Jigsaw, Q&A, Demonstration.

Output ONLY valid JSON with this EXACT structure.
⚠️ LANGUAGE REMINDER: ALL text values MUST be in the language specified by the LANGUAGE instruction above. If Kiswahili -> ALL values KISWAHILI. If English -> ALL values ENGLISH. CHECK every field before outputting!
{{
    "main_competence": "[Competence in the language specified above]",
    "specific_competence": "[Specific competence in the language specified above]",
    "main_activity": "[Main activity in the language specified above]",
    "specific_activity": "[Specific activity in the language specified above]",
    "teaching_resources": "[Resources in the language specified above]",
    "references": "[References in the language specified above]",
    "lesson_development": [
        {{"stage": "[Stage 1 - language specified]", "time": "{intro_time:02d}", "teaching_activities": "[language specified]", "learning_activities": "[language specified]", "assessment_criteria": "[language specified]"}},
        {{"stage": "[Stage 2 - language specified]", "time": "{dev_time:02d}", "teaching_activities": "[language specified]", "learning_activities": "[language specified]", "assessment_criteria": "[language specified]"}},
        {{"stage": "[Stage 3 - language specified]", "time": "{design_time:02d}", "teaching_activities": "[language specified]", "learning_activities": "[language specified]", "assessment_criteria": "[language specified]"}},
        {{"stage": "[Stage 4 - language specified]", "time": "{real_time:02d}", "teaching_activities": "[language specified]", "learning_activities": "[language specified]", "assessment_criteria": "[language specified]"}}
    ],
    "remarks": "[Remarks in the language specified above]"
}}

Return ONLY the JSON object. ALL content must be specific to {topic.name}."""

                response = client.models.generate_content(model=model_name, contents=prompt)
                response_text = response.text

                cleaned = re.sub(r'```json\\s*', '', response_text)
                cleaned = re.sub(r'```\\s*', '', cleaned).strip()

                start_idx = cleaned.find('{')
                end_idx = cleaned.rfind('}')
                lesson_data = None
                if start_idx != -1 and end_idx != -1:
                    json_str = cleaned[start_idx:end_idx + 1]
                    try:
                        lesson_data = json.loads(json_str)
                    except json.JSONDecodeError:
                        try:
                            lesson_data = json.loads(_sanitize_json_control_chars(json_str))
                        except json.JSONDecodeError:
                            pass

                if lesson_data:
                    # Convert teaching_resources to list if it's a string
                    tr = lesson_data.get('teaching_resources', '')
                    if isinstance(tr, str):
                        tr = [x.strip() for x in tr.split(',') if x.strip()] or ['TIE textbook']
                    
                    # Save lesson plan to DB
                    lp = LessonPlan.objects.create(
                        student=None,
                        school=school_obj,
                        subject=subj_obj,
                        class_name=class_name,
                        term=term,
                        year=int(year),
                        teacher_name=teacher_name or teacher.full_name,
                        topic=topic.name,
                        subtopic=subtopic_name or '',
                        date=timezone.now().date(),
                        duration=duration,
                        education_level=({'primary school': 'primary', 'ordinary level': 'ordinary', 'advanced level': 'advanced'}).get((education_level or '').lower(), 'ordinary'),
                        main_competence=lesson_data.get('main_competence', ''),
                        specific_competence=lesson_data.get('specific_competence', ''),
                        previous_knowledge=lesson_data.get('main_activity', lesson_data.get('specific_activity', '')),
                        learning_objectives=[lesson_data.get('specific_activity', 'By the end students should be able to...')],
                        teaching_methods=[],
                        teaching_resources=tr,
                        lesson_development=lesson_data.get('lesson_development', []),
                        remarks=lesson_data.get('remarks', ''),
                        generated_by_ai=True,
                    )
                    cache.delete('curriculum_landing_stats')
                    results.append({
                        'id': lp.id,
                        'topic': topic.name,
                        'subtopic': subtopic_name,
                        'success': True,
                    })
                else:
                    errors.append(f"{topic.name}: AI parsing failed")
                    results.append({
                        'topic': topic.name,
                        'success': False,
                        'error': 'AI parsing failed',
                    })
            except Exception as topic_err:
                errors.append(f"{topic.name}: {str(topic_err)[:100]}")
                results.append({
                    'topic': topic.name,
                    'success': False,
                    'error': str(topic_err)[:100],
                })

        return JsonResponse({
            'success': True,
            'results': results,
            'total': len(topics),
            'generated': sum(1 for r in results if r.get('success')),
            'failed': sum(1 for r in results if not r.get('success')),
            'errors': errors[:5],
        })

    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


# =============================================================================
# AJAX: Generate ONE lesson plan (for topic-by-topic progress bar)
# =============================================================================

@require_POST
def ajax_generate_one_lesson(request):
    """Generate a single lesson plan for a given topic. Used by the frontend
    to iterate topic-by-topic with real-time progress.

    NOTE: Uses the SAME rich prompt as the single-topic generator
    (ajax_generate_lessonplan) so that "Generate Full Subject" produces
    equally COMPLETE lesson plans — student statistics, numbered
    competences, content matching, TIE references, detailed IDDR stages.
    """
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)

    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)

    try:
        data = json.loads(request.body)
        subject_id = data.get('subject_id', '')
        subject_name = data.get('subject', '').strip()
        class_name = data.get('class_name', '').strip()
        education_level = data.get('education_level', '')
        stream = data.get('stream', '')
        term = data.get('term', 'I')
        year = data.get('year', 2026)
        duration = int(data.get('duration', 40))
        total_boys = data.get('total_boys', '')
        total_girls = data.get('total_girls', '')
        total_students = data.get('total_students', '')
        present_boys = data.get('present_boys', '')
        present_girls = data.get('present_girls', '')
        present_students = data.get('present_students', '')
        absent_boys = data.get('absent_boys', '')
        absent_girls = data.get('absent_girls', '')
        absent_students = data.get('absent_students', '')
        teacher_name = data.get('teacher_name', '')
        school_name = data.get('school_name', '')
        topic_name = data.get('topic', '').strip()
        subtopic_name = data.get('subtopic', '').strip()
        topic_index = int(data.get('topic_index', 0))
        total_topics = int(data.get('total_topics', 1))

        if not topic_name:
            return JsonResponse({'success': False, 'error': 'Topic inahitajika'}, status=400)

        full_class = f"{class_name}{stream}" if stream else class_name
        # IDDR time allocation (15% / 40% / 30% / 15%), jumla = duration
        intro_time = max(1, round(duration * 0.15))
        dev_time = max(1, round(duration * 0.40))
        design_time = max(1, round(duration * 0.30))
        real_time = max(0, duration - intro_time - dev_time - design_time)

        # Handle missing school (match ajax_generate_lessonplan leniency)
        school_obj = teacher.school
        if not school_obj and school_name:
            school_obj = School.objects.filter(name__iexact=school_name).first()
        # Allow empty school - LP saves without school if not found

        # Get subject object
        subj_obj = Subject.objects.filter(id=subject_id).first() or Subject.objects.filter(name__iexact=subject_name).first()
        if not subj_obj:
            return JsonResponse({'success': False, 'error': f'Somo "{subject_name}" halipatikani'}, status=404)

        # ── Auto-fill subtopic from syllabus (DB) if not provided ──
        # (Full Subject mode sends no subtopic — we fetch the first real
        #  subtopic so every lesson plan is as complete as single-topic.)
        if not subtopic_name and subj_obj:
            # Class-scoped first (like ajax_get_topics_db), then broad fallback
            topic_row = (
                SubjectTopic.objects.filter(
                    subject=subj_obj, class_name__iexact=class_name,
                    name__iexact=topic_name,
                ).first()
                or SubjectTopic.objects.filter(
                    subject=subj_obj, name__iexact=topic_name,
                ).first()
            )
            if topic_row:
                first_sub = TopicSubtopic.objects.filter(topic=topic_row).order_by('order').first()
                if first_sub:
                    subtopic_name = first_sub.name

        # ── Language: manual selection or auto-detect ──
        _lp_tlm = teacher  # Already fetched
        _lp_language = data.get('language', getattr(_lp_tlm, 'preferred_language', 'auto') if _lp_tlm else 'auto')
        _lp_school_level = _lp_tlm.school.level if _lp_tlm and _lp_tlm.school else ''
        lp_language_instruction = _get_lp_language_instruction(_lp_language, subject_name, _lp_school_level)

        # ── Muundo / Format: 'table' (IDDR) au 'notable' (E-Logbook bila jedwali) ──
        fmt = (data.get('format') or 'table').lower()
        period = data.get('period', '')
        period_time = data.get('time', '')

        if fmt == 'notable':
            prompt = _notable_lp_prompt(
                teacher_name=teacher_name, school_name=school_name, subject=subject_name,
                full_class=full_class, class_name=class_name, education_level=education_level,
                term=term, year=year, duration=duration, topic=topic_name, subtopic=subtopic_name,
                total_boys=total_boys, total_girls=total_girls, total_students=total_students,
                present_boys=present_boys, present_girls=present_girls, present_students=present_students,
                period=period, time=period_time, lp_language_instruction=lp_language_instruction,
            )
        else:
            fmt = 'table'
            # ── RICH PROMPT — same quality as the single-topic generator ──
            prompt = f"""Generate a TEACHER'S LESSON PLAN for a Tanzanian {education_level} classroom following the OFFICIAL TAMISEMI (PRIME MINISTER'S OFFICE - REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT) format.

============================================
PRIME MINISTER'S OFFICE
REGIONAL ADMINISTRATION AND LOCAL GOVERNMENT
TEACHER'S LESSON PLAN
============================================

School: {school_name or '[School Name]'}
Teacher's Name: {teacher_name}
Subject: {subject_name}
Form/Class: {full_class}
Date: {datetime.now().strftime('%d/%m/%Y')}

Main Topic: {topic_name}
Sub-topic: {subtopic_name or 'N/A'}

Main Competence: Numbered format "1.0 Topic Name" - the REAL numbered competence from the Tanzanian syllabus for this subject/class.
Specific Competence: The REAL specific competence from the syllabus for this subtopic.

Term: {term}, Year: {year}
Duration: {duration} minutes

{lp_language_instruction}

-- STUDENT STATISTICS --
Registered Boys: {total_boys or 'N/A'}, Registered Girls: {total_girls or 'N/A'}, Total: {total_students or 'N/A'}
Present Boys: {present_boys or 'N/A'}, Present Girls: {present_girls or 'N/A'}, Present Total: {present_students or 'N/A'}
Absent Boys: {absent_boys or 'N/A'}, Absent Girls: {absent_girls or 'N/A'}, Absent Total: {absent_students or 'N/A'}

-- TEACHING PROCESS (IDDR Model) --

CRITICAL REQUIREMENTS - MUST FOLLOW EXACTLY:

!!! CONTENT MATCHING (CRITICAL): ALL content below MUST be specifically about:
   - Subject: {subject_name} (do NOT use a different subject)
   - Class: {full_class} (do NOT use a different form level)
   - Main Topic: \"{topic_name}\" (ALL content must relate DIRECTLY to this topic)
   - Sub-topic: \"{subtopic_name or 'N/A'}\" (ALL content must relate DIRECTLY to this subtopic)
   FAILURE: If you use content for a different topic, subject, or class, the output is WRONG.

1. main_competence: Use numbered format like \"1.0 Topic Name\" - the REAL Tanzanian syllabus competence for {subject_name} {full_class}
2. specific_competence: REAL subtopic-specific competence from the {subject_name} syllabus for this subtopic
3. specific_activity: Start with \"By the end of this lesson, students should be able to:\" then list 2-3 measurable outcomes SPECIFIC to \"{topic_name}\" and \"{subtopic_name or 'N/A'}\"
4. references: Use the LATEST TIE textbook format - \"Tanzania Institute of Education. (2024). {subject_name} for Secondary Schools Student's Book. Tanzania Institute of Education.\" If primary: \"Tanzania Institute of Education. (2024). {subject_name} for Primary Schools Pupil's Book. Tanzania Institute of Education.\"
5. teaching_resources: MUST include specific, real resources for THIS topic (not generic) - e.g. TIE textbook pages, charts, real specimens, manila sheets, markers
6. remarks: Must be a detailed paragraph evaluating student achievement, specific challenges faced, and concrete way forward
7. student_statistics: Provide registered/present counts for girls and boys

!!! ALL lesson_development stages MUST use the EXACT topic \"{topic_name}\" and subtopic \"{subtopic_name or 'N/A'}\":
   - Introduction: relate directly to \"{topic_name}\"
   - Competence Development: explore \"{topic_name}\" / \"{subtopic_name or 'N/A'}\" specifically
   - Design: apply \"{topic_name}\" in real-life contexts
   - Realisation: assess understanding of \"{topic_name}\" / \"{subtopic_name or 'N/A'}\"

Lesson Development uses the IDDR Model with these 5 columns per stage: stage, time, teaching_activities, learning_activities, assessment_criteria. Each stage MUST have detailed, Tanzania-specific content using CBC methodologies.

Output ONLY valid JSON with this EXACT structure.
⚠️ LANGUAGE REMINDER: ALL text values MUST be in the language specified by the LANGUAGE instruction above. If Kiswahili -> ALL values KISWAHILI. If English -> ALL values ENGLISH. CHECK every field before outputting!
{{
    "main_competence": "1.0 [Competence description in the language specified above]",
    "specific_competence": "[Specific competence in the language specified above]",
    "main_activity": "[Main learning activity in the language specified above]",
    "specific_activity": "[Specific learning activity in the language specified above]",
    "teaching_resources": "[Teaching resources in the language specified above]",
    "references": "[References in the language specified above]",
    "student_statistics": {{"registered_girls": "", "registered_boys": "", "present_girls": "", "present_boys": ""}},
    "lesson_development": [
        {{"stage": "[Stage 1 name in the language specified]", "time": "{intro_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 2 name in the language specified]", "time": "{dev_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 3 name in the language specified]", "time": "{design_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}},
        {{"stage": "[Stage 4 name in the language specified]", "time": "{real_time:02d}", "teaching_activities": "[Description in the language specified]", "learning_activities": "[Description in the language specified]", "assessment_criteria": "[Criteria in the language specified]"}}
    ],
    "remarks": "[Remarks in the language specified above]"
}}

All text values must be plain strings. Use REAL Tanzanian content. Return ONLY the JSON object, no extra text."""

        response = client.models.generate_content(model=model_name, contents=prompt)
        response_text = response.text

        cleaned = re.sub(r'```json\\s*', '', response_text)
        cleaned = re.sub(r'```\\s*', '', cleaned).strip()

        start_idx = cleaned.find('{')
        end_idx = cleaned.rfind('}')
        lesson_data = None
        if start_idx != -1 and end_idx != -1:
            json_str = cleaned[start_idx:end_idx + 1]
            try:
                lesson_data = json.loads(json_str)
            except json.JSONDecodeError:
                try:
                    lesson_data = json.loads(_sanitize_json_control_chars(json_str))
                except json.JSONDecodeError:
                    lesson_data = None

        if lesson_data is None:
            # Fallback: sensible defaults (same as single-topic generator) so
            # a Full Subject run never fails on a JSON parsing hiccup.
            lesson_data = {
                "main_competence": f"1.0 {topic_name} - Demonstrate understanding of {topic_name}",
                "specific_competence": f"Explain key concepts of {topic_name} based on the Tanzanian syllabus",
                "main_activity": f"Within 1 period students should be able to describe and apply {topic_name}",
                "specific_activity": f"By the end of this lesson, students should be able to:\n- Define {topic_name}\n- Explain key concepts of {topic_name}\n- Apply {topic_name} in real-life situations",
                "teaching_resources": "TIE textbook, Chalkboard/Whiteboard, Charts, Real objects, Manila sheets, Markers",
                "references": f"Tanzania Institute of Education. (2024). {subject_name} for Secondary Schools Student's Book. Tanzania Institute of Education.",
                "lesson_development": [
                    {"stage": "Introduction", "time": f"{intro_time:02d}", "teaching_activities": f"Display pictures/video about {topic_name}. Ask students questions to activate prior knowledge.", "learning_activities": "Observe pictures and respond to questions.", "assessment_criteria": "Questions about the lesson are answered."},
                    {"stage": "Competence Development", "time": f"{dev_time:02d}", "teaching_activities": f"Guide students in groups to explore {topic_name}. Provide guiding questions and resources.", "learning_activities": "Discuss in groups and share findings.", "assessment_criteria": "Concepts taught are clearly explained."},
                    {"stage": "Design", "time": f"{design_time:02d}", "teaching_activities": f"Ask students to apply knowledge of {topic_name} in real-life contexts through exercises.", "learning_activities": "Complete exercises and present findings.", "assessment_criteria": "Correct application of concepts."},
                    {"stage": "Realisation", "time": f"{real_time:02d}", "teaching_activities": "Assess student understanding through oral questions or short quiz. Provide feedback.", "learning_activities": "Respond to assessment questions and reflect.", "assessment_criteria": "Achievement of lesson objectives."}
                ],
                "student_statistics": {"registered_girls": "", "registered_boys": "", "present_girls": "", "present_boys": ""},
                "remarks": f"The students were able to explain {topic_name} due to the use of interactive teaching and learning methods. However, some students need more clarification. I will address this in the next lesson through remedial activities."
            }

        # ── E-Logbook (bila jedwali): normalize keys za display + DB ──
        if fmt == 'notable':
            lesson_data = _normalize_notable_lp(lesson_data, topic=topic_name, subtopic=subtopic_name, subject=subject_name)

        tr = lesson_data.get('teaching_resources', '')
        if isinstance(tr, str):
            tr = [x.strip() for x in tr.split(',') if x.strip()] or ['TIE textbook']

        ed_level = ({'primary school': 'primary', 'ordinary level': 'ordinary', 'advanced level': 'advanced'}).get((education_level or '').lower(), 'ordinary')

        # Build lesson_development for DB (map new keys to old keys, same as single-topic)
        lp_development = []
        for stage in lesson_data.get('lesson_development', []):
            lp_development.append({
                'stage': stage.get('stage', ''),
                'time': stage.get('time', '') + ' min',
                'teacher_activities': stage.get('teaching_activities', ''),
                'student_activities': stage.get('learning_activities', ''),
                'assessment_criteria': stage.get('assessment_criteria', ''),
            })

        lp = LessonPlan.objects.create(
            student=None,
            school=school_obj,
            subject=subj_obj,
            class_name=class_name,
            term=term,
            year=int(year),
            teacher_name=teacher_name or teacher.full_name,
            topic=topic_name,
            subtopic=subtopic_name or '',
            date=timezone.now().date(),
            duration=duration,
            education_level=ed_level,
            total_boys=int(total_boys) if total_boys else 0,
            total_girls=int(total_girls) if total_girls else 0,
            total_students=int(total_students) if total_students else 0,
            present_boys=int(present_boys) if present_boys else 0,
            present_girls=int(present_girls) if present_girls else 0,
            present_students=int(present_students) if present_students else 0,
            main_competence=lesson_data.get('main_competence', ''),
            specific_competence=lesson_data.get('specific_competence', ''),
            previous_knowledge=lesson_data.get('specific_activity', ''),
            learning_objectives=lesson_data.get('learning_objectives') or [lesson_data.get('specific_activity', 'By the end students should be able to...')],
            teaching_methods=[m for m in str(lesson_data.get('teaching_methods', '')).split(',') if m.strip()] if fmt == 'notable' else [],
            teaching_resources=tr,
            lesson_development=lp_development,
            remarks=lesson_data.get('remarks', ''),
            format=fmt,
            generated_by_ai=True,
        )
        cache.delete('curriculum_landing_stats')

        return JsonResponse({
            'success': True,
            'lp_id': lp.id,
            'topic': topic_name,
            'subtopic': subtopic_name or '',
            'topic_index': topic_index,
            'total_topics': total_topics,
            'data': lesson_data,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': str(e)[:200],
            'topic': data.get('topic', '') if 'data' in dir() else '',
        }, status=500)


def my_lessons(request):
    """Show all lesson plans generated by this teacher, grouped by subject."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:my_lessons')}")
    
    # Get all lesson plans for this teacher (by teacher_name + school)
    lessons = LessonPlan.objects.filter(
        teacher_name=teacher.full_name,
        school=teacher.school,
    ).select_related('subject').order_by('-created_at')[:100]
    
    # Group by subject
    from collections import defaultdict
    grouped = defaultdict(list)
    for lp in lessons:
        subj_name = lp.subject.name if lp.subject else 'General'
        grouped[subj_name].append(lp)
    
    return render(request, 'curriculum/my_lessons.html', {
        'teacher': teacher,
        'grouped_lessons': dict(grouped),
        'total_lessons': lessons.count(),
    })


# =============================================================================
# EXAM GENERATOR — NECTA FORMAT (Primary / O-Level / A-Level)
# =============================================================================

_EXAM_TYPE_LABELS = dict(GeneratedExam.EXAM_TYPE_CHOICES)
_EXAM_LEVEL_LABELS = dict(GeneratedExam.EDUCATION_LEVEL_CHOICES)


def _safe_marks(val):
    """Safely convert a marks value (int, float or numeric string) to int."""
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0


def _exam_probe(education_level, class_name, language='english'):
    """Build an unsaved GeneratedExam so we reuse the model's NECTA helpers
    (assessment_name / necta_header_lines / duration_display) — single source of truth."""
    return GeneratedExam(
        education_level=education_level,
        class_name=class_name or '',
        language=language or 'english',
    )


def _exam_necta_header_lines(education_level, class_name, language):
    """Official NECTA paper header lines — via GeneratedExam.necta_header_lines."""
    return _exam_probe(education_level, class_name, language).necta_header_lines


def _parse_exam_json(response_text):
    """Parse AI exam response into a dict with 'title', 'instructions', 'sections'."""
    cleaned = re.sub(r'```(?:json)?\s*', '', response_text)
    cleaned = re.sub(r'```\s*', '', cleaned).strip()

    def _extract_obj(text):
        start = text.find('{')
        if start == -1:
            return None
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == '\\' and in_str:
                esc = True
                continue
            if ch == '"' and not esc:
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    candidate = text[start:i + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        try:
                            return json.loads(_sanitize_json_control_chars(candidate))
                        except json.JSONDecodeError:
                            continue
        # Fallback: fix unbalanced braces
        candidate = text[start:]
        if candidate.count('"') % 2 == 1:
            candidate += '"'
        open_b = candidate.count('{')
        close_b = candidate.count('}')
        if open_b > close_b:
            candidate += '}' * (open_b - close_b)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            try:
                return json.loads(_sanitize_json_control_chars(candidate))
            except json.JSONDecodeError:
                return None

    data = _extract_obj(cleaned)
    if data is None:
        # Sometimes AI returns a bare array of sections
        arr_start = cleaned.find('[')
        if arr_start != -1:
            try:
                arr = json.loads(cleaned[arr_start:])
                if isinstance(arr, list):
                    data = {'sections': arr}
            except json.JSONDecodeError:
                pass

    if not isinstance(data, dict):
        data = {'sections': []}

    sections = data.get('sections') or data.get('questions') or []
    # Normalize: if sections is a flat list of questions, wrap into one section
    normalized = []
    if isinstance(sections, list):
        for sec in sections:
            if isinstance(sec, dict):
                qs = sec.get('questions') or []
                # If this dict looks like a single question, wrap it
                if not qs and (sec.get('text') or sec.get('question')):
                    qs = [sec]
                if qs or sec.get('section'):
                    normalized.append({
                        'section': sec.get('section') or sec.get('name') or 'A',
                        'instructions': sec.get('instructions') or '',
                        'questions': qs,
                    })
    if not normalized:
        # Flat list of questions
        normalized = [{'section': 'A', 'instructions': '', 'questions': sections}]

    # Clean questions
    for sec in normalized:
        clean_qs = []
        for i, q in enumerate(sec.get('questions', []) or []):
            if isinstance(q, dict):
                clean_qs.append({
                    'number': q.get('number') or (i + 1),
                    'text': q.get('text') or q.get('question') or '',
                    'marks': _safe_marks(q.get('marks')),
                    'answer': q.get('answer') or q.get('correct_answer') or '',
                    'topic': q.get('topic') or '',
                })
        sec['questions'] = clean_qs

    total = sum(
        q.get('marks', 0)
        for sec in normalized for q in sec.get('questions', [])
    )

    return {
        'title': data.get('title') or '',
        'instructions': data.get('instructions') or '',
        'sections': normalized,
        'total_marks': data.get('total_marks') or total,
    }


def _exam_language_instruction(language, education_level, subject_name):
    """Strong language rule for exam generation.

    Returns a tuple: (instruction_text, resolved_language)
    - 'auto' (default): Primary (except English subject) → KISWAHILI;
      Secondary / A-Level (except Kiswahili subject) → ENGLISH.
    - Explicit 'kiswahili' / 'english' choice wins.
    """
    subj_lower = (subject_name or '').lower()
    lang = (language or 'auto').lower()
    level_lower = (education_level or '').lower()

    is_english_subject = subj_lower in ('english', 'english language')
    is_kiswahili_subject = subj_lower in ('kiswahili', 'swahili')
    is_primary = level_lower == 'primary'

    # ── Resolve 'auto' ──
    if lang == 'auto':
        if is_kiswahili_subject:
            lang = 'kiswahili'
        elif is_primary and not is_english_subject:
            lang = 'kiswahili'
        else:
            lang = 'english'

    if lang == 'kiswahili':
        return (
            "\n" +
            "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
            "🚨 KANUNI YA LUGHA: KILA KITU (maswali, majibu, maelekezo ya sections, na\n" +
            "instructions za mtihani mzima) LAZIMA kiandikwe kwa KISWAHILI KAMILI.\n" +
            "Hakuna Kiingereza kinachokubalika katika question text au answers.\n" +
            "(Isipokuwa majina ya istilahi za kipekee kama 'cell', 'DNA' n.k.)\n" +
            "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n",
            'kiswahili',
        )
    # ENGLISH default (Secondary / A-Level / Primary English subject)
    return (
        "\n" +
        "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n" +
        "🚨 LANGUAGE RULE: EVERYTHING (questions, answers, section instructions and\n" +
        "the whole paper instructions) MUST be written in ENGLISH ONLY. Do NOT mix\n" +
        "any Kiswahili into the question text or answers.\n" +
        "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n",
        'english',
    )


def exam_generator_view(request):
    """Exam generator page — teacher picks level/class/subject/type then AI generates."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:exam_generator')}")

    education_levels = EducationLevel.objects.all().order_by('order')
    subjects = Subject.objects.all().order_by('name')

    from django.db.models import Count as _C
    my_exams = GeneratedExam.objects.filter(teacher=teacher).order_by('-created_at')[:30]
    exams_count = GeneratedExam.objects.filter(teacher=teacher).count()
    exams_by_type = [
        {'exam_type': t['exam_type'],
         'label': _EXAM_TYPE_LABELS.get(t['exam_type'], t['exam_type']),
         'count': t['count']}
        for t in GeneratedExam.objects.filter(teacher=teacher)
        .values('exam_type').annotate(count=_C('id')).order_by('-count')
    ]
    exams_by_subject = list(
        GeneratedExam.objects.filter(teacher=teacher).values('subject_name')
        .annotate(count=_C('id')).order_by('-count')
    )

    teacher_info = {
        'name': teacher.full_name,
        'school': teacher.school.name if teacher.school else '',
        'class_name': teacher.class_name or '',
        'subject_id': teacher.subject_id or '',
        'subject_name': teacher.subject.name if teacher.subject else '',
    }

    return render(request, 'curriculum/exam_generator.html', {
        'teacher': teacher,
        'education_levels': education_levels,
        'subjects': subjects,
        'my_exams': my_exams,
        'exams_count': exams_count,
        'exams_by_type': exams_by_type,
        'exams_by_subject': exams_by_subject,
        'teacher_info': teacher_info,
    })


@csrf_exempt
def ajax_generate_exam(request):
    """AI generates an exam in NECTA format and saves it."""
    if client is None:
        return JsonResponse({'success': False, 'error': 'Huduma ya AI haitumiki. Ufunguo wa API haujawekwa.'}, status=503)
    if request.method != 'POST':
        return JsonResponse({'success': False}, status=400)

    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Tafadhali jisajili kwanza.'}, status=401)

    try:
        data = json.loads(request.body)
        education_level = data.get('education_level', 'ordinary')
        class_name = (data.get('class_name') or '').strip()
        subject_id = data.get('subject_id')
        subject_name = (data.get('subject') or '').strip()
        exam_type = data.get('exam_type', 'TEST')
        duration = int(data.get('duration', 120))
        total_marks = int(data.get('total_marks', 100))
        question_count = int(data.get('question_count', 20))
        language = data.get('language', 'english')
        topics_input = (data.get('topics') or '').strip()
        term = (data.get('term') or '').strip()
        year = int(data.get('year', 2026))

        if not class_name or not subject_name:
            return JsonResponse({'success': False, 'error': 'Tafadhali jaza darasa (class) na somo (subject).'}, status=400)

        force_regenerate = bool(data.get('force_regenerate', False))
        if not force_regenerate:
            try:
                import hashlib as _hl
                _cache_key = 'exam:' + _hl.md5(json.dumps({
                    'el': education_level, 'cls': class_name, 'subj': subject_name,
                    'type': exam_type, 'dur': duration, 'tm': total_marks,
                    'qc': question_count, 'lang': language, 'top': topics_input,
                    'term': term, 'yr': year,
                }, sort_keys=True).encode()).hexdigest()
                _cached = cache.get(_cache_key)
                if _cached and isinstance(_cached, dict) and _cached.get('exam_id'):
                    return JsonResponse({**_cached, 'cached': True})
            except Exception as _ce:
                logger.warning(f"[Exam] cache lookup failed: {_ce}")

        subject_obj = Subject.objects.filter(id=subject_id).first() if subject_id else None
        school_name = teacher.school.name if teacher.school else ''
        teacher_name = teacher.full_name

        level_label = _EXAM_LEVEL_LABELS.get(education_level, education_level)
        type_label = _EXAM_TYPE_LABELS.get(exam_type, exam_type)
        lang_rule, resolved_language = _exam_language_instruction(language, education_level, subject_name)

        topics_hint = f"COVER THESE TOPICS (spread questions evenly): {topics_input}" if topics_input else "COVER the official TIE syllabus topics for this subject/class."

        # NECTA-style time label, e.g. 150 → '2:30 Hours' / 'Saa 2:30'
        _dur_h = duration // 60
        _dur_m = duration % 60
        _time_label = f"{_dur_h}:{_dur_m:02d} Hours" if _dur_h else f"{_dur_m} minutes"
        if resolved_language == 'kiswahili':
            _time_label = f"Saa {_dur_h}:{_dur_m:02d}" if _dur_h else f"Dakika {_dur_m}"
        # Official NECTA paper header lines for the prompt
        _hdr = _exam_necta_header_lines(education_level, class_name, resolved_language)
        _header_text = '\n'.join(_hdr)

        # ── Level-specific NECTA format (Primary = PSLE 2024 / SFNA, Secondary = FTNA/CSEE CBA) ──
        is_primary = education_level == 'primary'
        cls_lower = (class_name or '').lower()
        is_lower_primary = bool(re.search(r'\b(std|standard|darasa(?:\s+la)?)\s*\.?\s*[1-4]\b', cls_lower))
        is_upper_primary = bool(re.search(r'\b(std|standard|darasa(?:\s+la)?)\s*\.?\s*[5-7]\b', cls_lower))

        if is_primary:
            if is_lower_primary or (not is_upper_primary):
                # SFNA (Std 1-4): Sections A + B, ~50 marks, 90 min
                level_format_rule = (
                    "PRIMARY SCHOOL FORMAT (SFNA — Standard Four National Assessment, NECTA exact format):\n"
                    "1. The paper consists of SECTIONS A and B ONLY (no Section C). Total marks = 50.\n"
                    "2. Section A (ALAMA 20): OBJECTIVE — multiple-choice items (chaguo A, B, C, D), matching items (linganisha), and true/false items. Each item carries 1 mark.\n"
                    "3. Section B (ALAMA 30): SHORT ANSWER / structured items — fill-in-the-blanks, short responses, simple problem solving with sub-items (a), (b), (c). Each item carries 2 marks.\n"
                    "4. Questions MUST be based on the official TIE new syllabus for {subject_name} {class_name} (Tanzania primary).\n"
                    "5. Use simple age-appropriate Kiswahili sentences (unless subject is English).\n"
                    "6. Time allowed: 1 hour 30 minutes.\n"
                    "7. Number questions continuously (1, 2, 3...).\n"
                    "8. Marks must sum to approximately {total_marks}."
                )
            else:
                # PSLE 2024 (Std 5-7): 6-8 questions, A=20/B=20/C=10, 50 marks, 100 min
                level_format_rule = (
                    "PRIMARY SCHOOL FORMAT (PSLE 2024 — Primary School Leaving Examination, improved NECTA format):\n"
                    "1. The paper consists of SECTIONS A, B and C with a TOTAL OF 6 TO 8 QUESTIONS only (NOT 30+). Total marks = 50.\n"
                    "2. Section A (ALAMA 20): OBJECTIVE — multiple-choice items (chaguo A, B, C, D or A-E), matching items (linganisha), and true/false items. Each item carries 1 mark.\n"
                    "3. Section B (ALAMA 20): SHORT ANSWER — fill-in-the-blanks, complete sentences, short responses based on passages/stories. Each item carries 2 marks.\n"
                    "4. Section C (ALAMA 10): ONE (1) structured question (composition / picture interpretation / map reading) divided into five (5) sub-items (a)-(e), each carrying 2 marks. NO long essay.\n"
                    "5. Follow the real subject question counts: Hisabati/Mathematics = 8 questions, Sayansi na Teknolojia = 8 questions, Kiswahili = 6 questions, English = 7 questions, Maarifa ya Jamii = 7 questions.\n"
                    "6. Questions MUST be based on the official TIE new syllabus for {subject_name} {class_name} (Tanzania primary).\n"
                    "7. Use simple age-appropriate Kiswahili sentences (unless subject is English).\n"
                    "8. Time allowed: 1 hour 40 minutes.\n"
                    "9. Number questions continuously (1, 2, 3...).\n"
                    "10. Marks must sum to approximately {total_marks}."
                )
        elif education_level == 'advanced':
            # ACSEE (Form 5-6): 3 hours, 100 marks — A=20 objective, B=40 (4×10), C=40 (2 essays of 20, answer one)
            level_format_rule = (
                "ADVANCED LEVEL FORMAT (ACSEE — Advanced Certificate of Secondary Education, NECTA exact style):\n"
                "1. The paper consists of sections A, B and C with a total of EIGHT (8) questions. Total marks = 100.\n"
                "2. Section A (20 marks): OBJECTIVE — multiple-choice items (chaguo A, B, C, D), matching items and true/false items. Each item carries 1 mark.\n"
                "3. Section B (40 marks): FOUR (4) short-answer / structured questions, each carrying 10 marks (4 x 10 = 40). Calculations, explanations, diagram interpretation, applying methods.\n"
                "4. Section C (40 marks): TWO (2) essay / long-answer questions, each carrying 20 marks. Candidates answer ONE (1) question from this section.\n"
                "5. Questions MUST be based on the official TIE advanced level syllabus for {subject_name} {class_name} in Tanzania.\n"
                "6. Number questions continuously across the whole paper (1 to 8).\n"
                "7. Difficulty increases from Section A to Section C.\n"
                "8. Total marks must sum to approximately {total_marks}. Time allowed: 3 hours."
            )
        else:
            level_format_rule = (
                "SECONDARY SCHOOL FORMAT (FTNA/CSEE — NECTA Competence-Based Assessment, exact format as LusaElimu):\n"
                "1. The paper consists of sections A, B and C with a total of TEN (10) questions. Answer ALL questions.\n"
                "2. Section A (15 marks): TWO (2) objective questions —\n"
                "   - Question 1: MULTIPLE CHOICE — ten (10) items, each carrying one (1) mark (total 10 marks). Each item has four options A, B, C, D on separate lines.\n"
                "   - Question 2: MATCHING ITEMS — five (5) items, each carrying one (1) mark (total 5 marks). Provide List A and List B.\n"
                "3. Section B (70 marks): SEVEN (7) short-answer questions, each carrying 10 marks (7 x 10 = 70 marks). Calculations, explanations, diagram/map interpretation, applying methods.\n"
                "4. Section C (15 marks): ONE (1) essay / long-answer question carrying 15 marks — analysis, problem-solving and real-life application.\n"
                "5. Questions MUST be based on the official TIE new syllabus (CBA) for {subject_name} {class_name} in Tanzania.\n"
                "6. Number questions continuously across the whole paper (1 to 10).\n"
                "7. Difficulty increases from Section A to Section C.\n"
                "8. Total marks must sum to approximately {total_marks}. Time allowed: 2 hours 30 minutes."
            )

        prompt = f"""You are a senior Tanzanian NECTA exam setter and curriculum expert. Generate a complete {type_label} examination paper for {subject_name} — {class_name} ({level_label}) in the official NECTA format.

The paper MUST carry this official NECTA header (print it at the top of the paper):
{_header_text}

EXAM DETAILS:
- Subject: {subject_name} | Class: {class_name} | Level: {level_label}
- Exam type: {type_label} | Year: {year} | Term: {term or 'N/A'}
- Time allowed: {_time_label} | Total marks: {total_marks}
- Number of questions: approximately {question_count}
- School: {school_name} | Teacher: {teacher_name}
- {topics_hint}
{lang_rule}

NECTA FORMAT RULES:
{level_format_rule}

OUTPUT: Return ONLY valid JSON (no markdown, no extra text) with this EXACT structure:
{{
  "title": "{subject_name} — {class_name} {type_label} Examination",
  "instructions": "General instructions for candidates, written EXACTLY like a real NECTA paper in the exam language. Example: 'This paper consists of sections A, B and C with a total of {total_marks} marks. Answer ALL questions in sections A and B and one (1) question from section C. Show all your working. Calculators may be used...' — for primary use: 'Karatasi hii ina sehemu A, B na C zenye jumla ya alama {total_marks}. Jibu maswali YOTE...'",
  "sections": [
    {{
      "section": "A",
      "instructions": "Official section instruction in the exam language, e.g. 'SECTION A (15 Marks): Answer ALL questions in this section.' / 'SEHEMU A (Alama 20): Jibu maswali YOTE katika sehemu hii.'",
      "questions": [
        {{"number": 1, "text": "...", "marks": 2, "answer": "...", "topic": "..."}}
      ]
    }}
  ],
  "total_marks": {total_marks}
}}

The "answer" field MUST contain the correct answer AND brief marking points (for the marking scheme). Question "text" must be the full question including options if multiple choice. Do NOT omit any field."""

        logger.info(f"[Exam Gen] Generating {type_label} for {subject_name} {class_name}")
        response = client.models.generate_content(model=model_name, contents=prompt)
        exam_data = _parse_exam_json(response.text)

        if not exam_data.get('sections'):
            return JsonResponse({'success': False, 'error': 'AI haikurejesha maswali. Jaribu tena.'}, status=500)

        total_qs = sum(len(s.get('questions', [])) for s in exam_data['sections'])
        if total_qs == 0:
            return JsonResponse({'success': False, 'error': 'Hakuna maswali yaliyopatikana. Jaribu tena.'}, status=500)

        # Collect topics covered
        topics_covered = []
        for sec in exam_data['sections']:
            for q in sec.get('questions', []):
                if q.get('topic') and q['topic'] not in topics_covered:
                    topics_covered.append(q['topic'])

        exam = GeneratedExam.objects.create(
            teacher=teacher,
            school=teacher.school,
            title=exam_data.get('title') or f"{subject_name} — {class_name} {type_label}",
            education_level=education_level,
            class_name=class_name,
            subject=subject_obj,
            subject_name=subject_name,
            exam_type=exam_type,
            term=term,
            year=year,
            duration_minutes=duration,
            total_marks=exam_data.get('total_marks') or total_marks,
            instructions=exam_data.get('instructions') or '',
            language=resolved_language,
            questions=exam_data['sections'],
            topics_covered=topics_covered,
        )

        _exam_payload = {
            'success': True,
            'exam_id': exam.id,
            'title': exam.title,
            'question_count': total_qs,
            'total_marks': exam.total_marks,
            'url': reverse('curriculum:exam_detail', args=[exam.id]),
        }
        try:
            import hashlib as _hl
            _cache_key = 'exam:' + _hl.md5(json.dumps({
                'el': education_level, 'cls': class_name, 'subj': subject_name,
                'type': exam_type, 'dur': duration, 'tm': total_marks,
                'qc': question_count, 'lang': language, 'top': topics_input,
                'term': term, 'yr': year,
            }, sort_keys=True).encode()).hexdigest()
            cache.set(_cache_key, _exam_payload, 60 * 60 * 24 * 7)
        except Exception:
            pass
        return JsonResponse(_exam_payload)
    except Exception as e:
        logger.exception("[Exam Gen] Error")
        return JsonResponse({'success': False, 'error': str(e)[:300]}, status=500)


def exam_detail_view(request, exam_id):
    """View a generated exam — NECTA-style paper + toggleable marking scheme."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:exam_generator')}")
    exam = get_object_or_404(GeneratedExam, id=exam_id, teacher=teacher)
    return render(request, 'curriculum/exam_detail.html', {
        'exam': exam,
        'teacher': teacher,
    })


def my_exams(request):
    """List all generated exams + progress statistics."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:my_exams')}")

    from django.db.models import Count as _C
    exams = GeneratedExam.objects.filter(teacher=teacher).order_by('-created_at')[:100]
    total = GeneratedExam.objects.filter(teacher=teacher).count()
    by_type = [
        {'exam_type': t['exam_type'],
         'label': _EXAM_TYPE_LABELS.get(t['exam_type'], t['exam_type']),
         'count': t['count']}
        for t in GeneratedExam.objects.filter(teacher=teacher)
        .values('exam_type').annotate(count=_C('id')).order_by('-count')
    ]
    by_subject = list(GeneratedExam.objects.filter(teacher=teacher).values('subject_name').annotate(count=_C('id')).order_by('-count'))
    by_class = list(GeneratedExam.objects.filter(teacher=teacher).values('class_name').annotate(count=_C('id')).order_by('-count'))

    return render(request, 'curriculum/my_exams.html', {
        'exams': exams,
        'total': total,
        'by_type': by_type,
        'by_subject': by_subject,
        'by_class': by_class,
        'teacher': teacher,
    })


@require_POST
def ajax_delete_exam(request):
    """Delete a generated exam."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False}, status=401)
    try:
        data = json.loads(request.body)
        exam = GeneratedExam.objects.get(id=data.get('exam_id'), teacher=teacher)
        exam.delete()
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)[:200]}, status=500)


def download_exam_pdf(request, exam_id, mode='paper'):
    """Download exam as PDF — mode: 'paper' (questions only) or 'marking' (with answers)."""
    from reportlab.lib.units import cm

    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('login')}?next={request.path}")
    exam = get_object_or_404(GeneratedExam, id=exam_id, teacher=teacher)
    include_answers = mode == 'marking'

    NAVY = colors.HexColor('#0A2B5E')
    GOLD = colors.HexColor('#C8900A')

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=1.6 * cm, rightMargin=1.6 * cm,
                            topMargin=1.4 * cm, bottomMargin=1.4 * cm)
    s_title = ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=13, textColor=NAVY, alignment=1, spaceAfter=2)
    s_sub = ParagraphStyle('s', fontName='Helvetica', fontSize=8.5, textColor=colors.HexColor('#4A5568'), alignment=1, spaceAfter=1)
    s_inst = ParagraphStyle('i', fontName='Helvetica', fontSize=8.5, textColor=colors.HexColor('#1A1A2E'), leading=11, spaceAfter=6)
    s_sec = ParagraphStyle('sec', fontName='Helvetica-Bold', fontSize=10, textColor=colors.white, backColor=NAVY, spaceAfter=2, leading=13)
    s_q = ParagraphStyle('q', fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#1A1A2E'), leading=12, spaceAfter=2)
    s_a = ParagraphStyle('a', fontName='Helvetica', fontSize=8.5, textColor=colors.HexColor('#0D4F2B'), leading=11, leftIndent=18, spaceAfter=6)

    story = []
    for line in exam.necta_header_lines:
        story.append(Paragraph(line, s_sub))
    story.append(Paragraph(exam.title, s_title))
    story.append(Paragraph(f"{exam.subject_name}  |  {exam.class_name}  |  {_EXAM_LEVEL_LABELS.get(exam.education_level, exam.education_level)}", s_sub))
    time_label = f"Time: {exam.duration_display}" if exam.language != 'kiswahili' else f"Muda: {exam.duration_display}"
    marks_label = f"Total Marks: {exam.total_marks}" if exam.language != 'kiswahili' else f"Alama Zote: {exam.total_marks}"
    story.append(Paragraph(f"{_EXAM_TYPE_LABELS.get(exam.exam_type, exam.exam_type)}  |  Muhula: {exam.term or '-'}  |  Mwaka: {exam.year}  |  {time_label}  |  {marks_label}", s_sub))
    story.append(HRFlowable(width="100%", thickness=1.5, color=GOLD, spaceBefore=4, spaceAfter=8))

    if exam.instructions:
        story.append(Paragraph(f"<b>INSTRUCTIONS:</b> {exam.instructions}", s_inst))

    sw = exam.language == 'kiswahili'
    for sec in exam.sections:
        sec_label = f"SEHEMU {sec.get('section', 'A')}" if sw else f"SECTION {sec.get('section', 'A')}"
        story.append(Paragraph(sec_label, s_sec))
        if sec.get('instructions'):
            story.append(Paragraph(sec['instructions'], s_inst))
        for q in sec.get('questions', []):
            num = q.get('number', '')
            marks = q.get('marks', 0)
            txt = q.get('text', '')
            marks_suffix = 'alama' if sw else 'marks'
            story.append(Paragraph(f"<b>{num}.</b> {txt} <b>({marks} {marks_suffix})</b>", s_q))
            if include_answers and q.get('answer'):
                ans_label = 'Jibu' if sw else 'Answer'
                story.append(Paragraph(f"<b>{ans_label}:</b> {q['answer']}", s_a))
        story.append(Spacer(1, 8))

    if include_answers:
        story.append(HRFlowable(width="100%", thickness=1.5, color=GOLD, spaceBefore=6))
        story.append(Paragraph("MARKING SCHEME / SCHEME YA KUSAHLIHIA",
                               ParagraphStyle('ms', fontName='Helvetica-Bold', fontSize=10, textColor=NAVY, alignment=1, spaceBefore=4)))

    story.append(Spacer(1, 10))
    story.append(Paragraph(f"Prepared by: {teacher.full_name}", s_sub))
    story.append(Paragraph(f"School: {teacher.school.name if teacher.school else '-'}", s_sub))

    doc.build(story)
    buffer.seek(0)
    suffix = 'marking' if include_answers else 'paper'
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{exam.title[:40].replace(chr(32), "_")}_{suffix}.pdf"'
    return response


def download_exam_word(request, exam_id, mode='paper'):
    """Download exam as Word (.docx)."""
    from docx import Document
    from docx.shared import Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('login')}?next={request.path}")
    exam = get_object_or_404(GeneratedExam, id=exam_id, teacher=teacher)
    include_answers = mode == 'marking'

    doc = Document()
    navy = RGBColor(0x0A, 0x2B, 0x5E)
    gold = RGBColor(0xC8, 0x90, 0x0A)
    green = RGBColor(0x0D, 0x4F, 0x2B)

    for line in exam.necta_header_lines:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(line)
        r.font.size = Pt(9)
        r.font.color.rgb = navy

    t = doc.add_paragraph()
    t.alignment = WD_ALIGN_PARAGRAPH.CENTER
    tr = t.add_run(exam.title)
    tr.bold = True
    tr.font.size = Pt(15)
    tr.font.color.rgb = navy

    time_label = f"Time: {exam.duration_display}" if exam.language != 'kiswahili' else f"Muda: {exam.duration_display}"
    marks_label = f"Total Marks: {exam.total_marks}" if exam.language != 'kiswahili' else f"Alama Zote: {exam.total_marks}"
    for line in [
        f"{exam.subject_name} | {exam.class_name} | {_EXAM_LEVEL_LABELS.get(exam.education_level, exam.education_level)}",
        f"{_EXAM_TYPE_LABELS.get(exam.exam_type, exam.exam_type)} | Muhula: {exam.term or '-'} | Mwaka: {exam.year} | {time_label} | {marks_label}",
    ]:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(line)
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x4A, 0x55, 0x68)

    if exam.instructions:
        ip = doc.add_paragraph()
        ip.add_run('INSTRUCTIONS: ').bold = True
        ip.add_run(exam.instructions)

    sw = exam.language == 'kiswahili'
    for sec in exam.sections:
        hp = doc.add_paragraph()
        sec_label = f"SEHEMU {sec.get('section', 'A')}" if sw else f"SECTION {sec.get('section', 'A')}"
        hr = hp.add_run(sec_label)
        hr.bold = True
        hr.font.size = Pt(12)
        hr.font.color.rgb = navy
        if sec.get('instructions'):
            doc.add_paragraph(sec['instructions'])
        for q in sec.get('questions', []):
            qp = doc.add_paragraph()
            marks_suffix = 'alama' if sw else 'marks'
            qr = qp.add_run(f"{q.get('number', '')}. {q.get('text', '')} ({q.get('marks', 0)} {marks_suffix})")
            qr.font.size = Pt(10)
            if include_answers and q.get('answer'):
                ap = doc.add_paragraph()
                ans_label = 'Jibu' if sw else 'Answer'
                ar = ap.add_run(f"{ans_label}: {q['answer']}")
                ar.font.size = Pt(9.5)
                ar.font.color.rgb = green
                ap.paragraph_format.left_indent = Pt(18)

    if include_answers:
        mp = doc.add_paragraph()
        mr = mp.add_run("MARKING SCHEME / SCHEME YA KUSAHLIHIA")
        mr.bold = True
        mr.font.size = Pt(12)
        mr.font.color.rgb = gold

    fp = doc.add_paragraph()
    fp.add_run(f"Prepared by: {teacher.full_name}  |  School: {teacher.school.name if teacher.school else '-'}")

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    suffix = 'marking' if include_answers else 'paper'
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    response['Content-Disposition'] = f'attachment; filename="{exam.title[:40].replace(chr(32), "_")}_{suffix}.docx"'
    return response


# =============================================================================
# AI PACE ADVISOR — remaining months vs remaining topics
# =============================================================================

_MONTH_NUM = {'JANUARY': 1, 'FEBRUARY': 2, 'MARCH': 3, 'APRIL': 4, 'MAY': 5, 'JUNE': 6,
              'JULY': 7, 'AUGUST': 8, 'SEPTEMBER': 9, 'OCTOBER': 10, 'NOVEMBER': 11, 'DECEMBER': 12}
_SW_TO_EN_MONTH = {v: k for k, v in SWAHILI_MONTHS.items()}


def _scheme_progress(scheme):
    """Compute progress stats from a SchemeOfWork: months elapsed, rows done, topics remaining."""
    rows = scheme.scheme_data if isinstance(scheme.scheme_data, list) else []
    today = timezone.now().date()
    current_month_num = today.month

    months_in_scheme = []
    for row in rows:
        m = (row.get('Month') or '').strip().upper()
        m = _SW_TO_EN_MONTH.get(m, m)
        if m in _MONTH_NUM and m not in months_in_scheme:
            months_in_scheme.append(m)
    months_in_scheme.sort(key=lambda m: _MONTH_NUM[m])

    total_rows = len(rows)
    rows_done = 0
    for row in rows:
        m = (row.get('Month') or '').strip().upper()
        m = _SW_TO_EN_MONTH.get(m, m)
        if m in _MONTH_NUM and _MONTH_NUM[m] < current_month_num:
            rows_done += 1
        elif m in _MONTH_NUM and _MONTH_NUM[m] == current_month_num:
            rows_done += 0.5  # halfway through current month
    rows_remaining = max(0, total_rows - int(rows_done))

    # Unique topic-ish entries from scheme rows
    topic_keys = []
    for row in rows:
        for key in ('Main Competence', 'Specific Competences', 'UMAHIRI MKUU', 'UMAHIRI MAHUSUSI'):
            val = (row.get(key) or '').strip()
            if val and val not in topic_keys:
                topic_keys.append(val)
                break

    total_months = len(months_in_scheme)
    months_done = sum(1 for m in months_in_scheme if _MONTH_NUM[m] < current_month_num)
    months_remaining = max(0, total_months - months_done)

    # End of school year = December
    end_of_year = today.replace(month=12, day=31)
    days_left = (end_of_year - today).days
    weeks_left = max(0, days_left // 7)

    return {
        'scheme': scheme,
        'total_rows': total_rows,
        'rows_done': int(rows_done),
        'rows_remaining': rows_remaining,
        'total_months': total_months,
        'months_done': months_done,
        'months_remaining': months_remaining,
        'months_in_scheme': months_in_scheme,
        'current_month': today.strftime('%B').upper(),
        'weeks_left': weeks_left,
        'days_left': days_left,
        'topics': topic_keys[:30],
        'percent_done': round((int(rows_done) / total_rows) * 100) if total_rows else 0,
    }


def pace_advisor(request):
    """AI Pace Advisor page — teacher picks a scheme; AI recommends teaching pace."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:pace_advisor')}")

    schemes = SchemeOfWork.objects.filter(
        school=teacher.school, teacher_name=teacher.full_name
    ).select_related('subject').order_by('-created_at')[:30]

    # Also allow schemes from other schools by the same teacher name
    if not schemes:
        schemes = SchemeOfWork.objects.filter(
            teacher_name=teacher.full_name
        ).select_related('subject').order_by('-created_at')[:30]

    return render(request, 'curriculum/pace_advisor.html', {
        'teacher': teacher,
        'schemes': schemes,
    })


@csrf_exempt
def ajax_pace_advice(request):
    """Generate AI advice about teaching pace from a scheme."""
    if request.method != 'POST':
        return JsonResponse({'success': False}, status=400)

    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza.'}, status=401)

    try:
        data = json.loads(request.body)
        scheme_id = data.get('scheme_id')
        # Scope to this teacher's own schemes
        scheme = SchemeOfWork.objects.filter(id=scheme_id, teacher_name=teacher.full_name).first()
        if not scheme:
            return JsonResponse({'success': False, 'error': 'Scheme haipatikani.'}, status=404)
        progress = _scheme_progress(scheme)

        subject_name = scheme.subject.name if scheme.subject else 'N/A'
        class_name = scheme.class_name
        term = scheme.term
        year = scheme.year

        topics_text = '\n'.join(f"- {t}" for t in progress['topics']) or "(hakuna topics zilizopatikana)"

        # Build a manual (non-AI) summary too
        summary = {
            'subject': subject_name,
            'class_name': class_name,
            'term': term,
            'year': year,
            'total_rows': progress['total_rows'],
            'rows_done': progress['rows_done'],
            'rows_remaining': progress['rows_remaining'],
            'percent_done': progress['percent_done'],
            'months_in_scheme': progress['months_in_scheme'],
            'current_month': progress['current_month'],
            'weeks_left': progress['weeks_left'],
            'days_left': progress['days_left'],
            'topics_remaining_count': len(progress['topics']),
        }

        if client is None:
            return JsonResponse({'success': True, 'summary': summary, 'advice': None,
                                 'warning': 'Huduma ya AI haipo — unaona hesabu tu.'})

        prompt = f"""You are an experienced Tanzanian education advisor for teachers. A teacher needs help finishing the syllabus on time.

SUBJECT: {subject_name}
CLASS: {class_name} | TERM: {term} | YEAR: {year}

PROGRESS DATA:
- Total scheme entries: {progress['total_rows']}
- Completed: {int(progress['rows_done'])} | Remaining: {progress['rows_remaining']} ({progress['percent_done']}% done)
- Months covered in scheme: {', '.join(progress['months_in_scheme'])}
- Current month: {progress['current_month']}
- Weeks left until end of December: {progress['weeks_left']} (about {progress['days_left']} days)
- Remaining topics/subjects in the syllabus: {progress['topics_remaining_count']}

TOPICS IN THE SYLLABUS:
{topics_text}

Give practical, specific advice in a mix of Kiswahili and English (teachers understand both). Include:
1. Current pace assessment: is the teacher ON TRACK, SLIGHTLY BEHIND, or FAR BEHIND?
2. Recommended pace: how many topics to cover per week and per month to finish by December.
3. A suggested weekly schedule for the remaining months (which topics, in what order, how many periods).
4. Strategies to catch up if behind (e.g. combining similar topics, prioritising examinable topics, revision drills).
5. What to do if the teacher is ahead (e.g. deepen understanding, mocks, project work).

Be concrete and encouraging. Use bullet points and short paragraphs."""

        response = client.models.generate_content(model=model_name, contents=prompt)
        return JsonResponse({'success': True, 'summary': summary, 'advice': response.text})
    except Exception as e:
        logger.exception("[Pace] Error")
        return JsonResponse({'success': False, 'error': str(e)[:300]}, status=500)


# =============================================================================
# RESULTS UPLOAD + AI ANALYSIS
# =============================================================================

def results_analysis(request):
    """Upload subject results (CSV/Excel) → AI analyses → recommends topics & students to support."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:results_analysis')}")
    return render(request, 'curriculum/results_analysis.html', {'teacher': teacher})


def _parse_results_file(uploaded_file):
    """Parse CSV/Excel upload into (headers, rows)."""
    import csv
    import io
    name = (uploaded_file.name or '').lower()
    if name.endswith('.csv'):
        content = uploaded_file.read().decode('utf-8-sig', errors='replace')
        reader = csv.reader(io.StringIO(content))
        rows = [r for r in reader if any(c.strip() for c in r)]
        if not rows:
            raise ValueError('Faili halina data')
        return rows[0], rows[1:]
    if name.endswith(('.xlsx', '.xlsm')):
        from openpyxl import load_workbook
        wb = load_workbook(uploaded_file, data_only=True)
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True))
        rows = [[('' if v is None else str(v).strip()) for v in r] for r in all_rows]
        rows = [r for r in rows if any(c for c in r)]
        if not rows:
            raise ValueError('Faili halina data')
        return rows[0], rows[1:]
    raise ValueError('Aina ya faili haitambuliki. Tumia CSV au Excel (.xlsx).')


def _extract_number(val):
    """Extract a float from a value or None."""
    try:
        return float(str(val).strip().replace('%', '').replace(',', ''))
    except (ValueError, TypeError):
        return None


@csrf_exempt
def ajax_analyze_results(request):
    """Analyze uploaded results: per-topic stats + AI recommendations."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza.'}, status=401)

    if request.method != 'POST':
        return JsonResponse({'success': False}, status=400)

    try:
        uploaded = request.FILES.get('file')
        if not uploaded:
            return JsonResponse({'success': False, 'error': 'Hakuna faili iliyopakiwa.'}, status=400)

        subject_name = request.POST.get('subject', '').strip()
        class_name = request.POST.get('class_name', '').strip()
        pass_mark = float(request.POST.get('pass_mark', 50) or 50)

        headers, rows = _parse_results_file(uploaded)
        if not rows:
            return JsonResponse({'success': False, 'error': 'Faili halina rekodi za wanafunzi.'}, status=400)

        # Identify name column (first column usually) and score columns
        score_cols = []
        for i, h in enumerate(headers[1:], start=1):
            hh = (h or '').strip()
            if hh and not _extract_number(hh):  # skip pure-number headers
                score_cols.append((i, hh))
        if not score_cols:
            # Fallback: treat each column after name as a score column
            score_cols = [(i, (h or f'Kolomu {i}').strip()) for i, h in enumerate(headers[1:], start=1)]

        students = []
        for r in rows:
            if len(r) < 2:
                continue
            name = (r[0] or '').strip()
            if not name:
                continue
            scores = {}
            for col_idx, col_name in score_cols:
                val = r[col_idx] if col_idx < len(r) else ''
                num = _extract_number(val)
                scores[col_name] = num if num is not None else None
            students.append({'name': name, 'scores': scores})

        if not students:
            return JsonResponse({'success': False, 'error': 'Hakuna wanafunzi walioonekana.'}, status=400)

        # ── Per-column (topic/subject) statistics ──
        col_stats = []
        for col_idx, col_name in score_cols:
            vals = [s['scores'].get(col_name) for s in students if s['scores'].get(col_name) is not None]
            if not vals:
                continue
            avg = round(sum(vals) / len(vals), 1)
            passed = sum(1 for v in vals if v >= pass_mark)
            col_stats.append({
                'name': col_name,
                'average': avg,
                'pass_count': passed,
                'total': len(vals),
                'pass_rate': round((passed / len(vals)) * 100) if vals else 0,
                'weak': avg < pass_mark,
            })
        col_stats.sort(key=lambda c: c['average'])

        # ── Student overall averages ──
        for s in students:
            vals = [v for v in s['scores'].values() if v is not None]
            s['average'] = round(sum(vals) / len(vals), 1) if vals else None
            s['passed'] = (s['average'] or 0) >= pass_mark
        students.sort(key=lambda s: (s['average'] or 0))

        class_avg = round(sum(s['average'] or 0 for s in students) / len(students), 1)
        below = [s for s in students if (s['average'] or 0) < pass_mark]
        pass_rate = round(((len(students) - len(below)) / len(students)) * 100)

        summary = {
            'subject': subject_name or (score_cols[0][1] if score_cols else ''),
            'class_name': class_name,
            'student_count': len(students),
            'class_average': class_avg,
            'pass_rate': pass_rate,
            'below_count': len(below),
            'weakest_columns': [c['name'] for c in col_stats[:5] if c['weak']],
            'strongest_columns': [c['name'] for c in reversed(col_stats[-3:])],
        }

        # Per-topic weak students list
        topic_students = []
        for c in col_stats:
            if c['weak']:
                weak_students = [s['name'] for s in students if (s['scores'].get(c['name']) or 0) < pass_mark]
                topic_students.append({'topic': c['name'], 'avg': c['average'], 'weak_students': weak_students[:15]})

        if client is None:
            return JsonResponse({'success': True, 'summary': summary, 'col_stats': col_stats,
                                 'students': students[:50], 'topic_students': topic_students,
                                 'advice': None, 'warning': 'Huduma ya AI haipo — unaona takwimu tu.'})

        weak_text = '\n'.join(f"- {c['name']}: wastani {c['average']} (faulu {c['pass_rate']}%)" for c in col_stats if c['weak']) or "(hakuna)"
        strong_text = '\n'.join(f"- {c['name']}: wastani {c['average']}" for c in reversed(col_stats[-3:])) or "(hakuna)"
        below_names = ', '.join(s['name'] for s in below[:20])

        prompt = f"""You are an experienced Tanzanian teacher-mentor and data analyst. Analyse these exam results and give practical advice.

SUBJECT: {subject_name or 'N/A'} | CLASS: {class_name or 'N/A'} | PASS MARK: {pass_mark}
STUDENTS: {len(students)} | CLASS AVERAGE: {class_avg} | PASS RATE: {pass_rate}% | BELOW PASS: {len(below)} students

WEAK TOPICS/AREAS (lowest averages):
{weak_text}

STRONG TOPICS/AREAS:
{strong_text}

STUDENTS WHO NEED MOST SUPPORT:
{below_names or '(hakuna)'}

Give advice (mix Kiswahili and English) covering:
1. Which topics MUST be re-taught and how (concrete strategies: remedial classes, group work, practical examples).
2. Specific students to give extra support and what kind (naming them).
3. How to group students for mixed-ability learning.
4. Suggestions for the next assessment (what to test, difficulty).
5. General teaching tips to lift the class average.
Use bullet points and short paragraphs."""

        response = client.models.generate_content(model=model_name, contents=prompt)
        return JsonResponse({
            'success': True,
            'summary': summary,
            'col_stats': col_stats,
            'students': students[:50],
            'topic_students': topic_students[:10],
            'advice': response.text,
        })
    except ValueError as ve:
        return JsonResponse({'success': False, 'error': str(ve)}, status=400)
    except Exception as e:
        logger.exception("[Results] Error")
        return JsonResponse({'success': False, 'error': str(e)[:300]}, status=500)


# =============================================================================
# NOTES & PAST PAPERS LIBRARY (Maktaba ya Notes na Past Papers)
# Levels zote: Primary (Std 1-6/7), Secondary (Form 1-4), Advanced (Form 5-6),
# VETA/Technical — kwa mtindo wa kimataifa (TIE content + Cambridge organization).
# =============================================================================

NECTA_LIBRARY_LINKS = {
    'primary': {
        'label': 'PSLE & SFNA (Shule za Msingi)',
        'exams': [
            {'code': 'PSLE', 'name': 'Primary School Leaving Examination (Std 7)'},
            {'code': 'SFNA', 'name': 'Standard Four National Assessment (Std 4)'},
        ],
        'url': 'https://maktaba.tetea.org/resources/',
    },
    'ordinary': {
        'label': 'CSEE & FTNA (Sekondari — Form 1-4)',
        'exams': [
            {'code': 'CSEE', 'name': 'Certificate of Secondary Education Examination (Form 4)'},
            {'code': 'FTNA', 'name': 'Form Two National Assessment (Form 2)'},
        ],
        'url': 'https://maktaba.tetea.org/resources/',
    },
    'advanced': {
        'label': 'ACSEE (Sekondari — Form 5-6)',
        'exams': [
            {'code': 'ACSEE', 'name': 'Advanced Certificate of Secondary Education Examination (Form 6)'},
        ],
        'url': 'https://maktaba.tetea.org/resources/',
    },
    'technical': {
        'label': 'NVA / NACTE (VETA na Vyuo vya Ufundi)',
        'exams': [
            {'code': 'NVA', 'name': 'National Vocational Awards (VETA)'},
            {'code': 'NACTE', 'name': 'NACTE assessments (NTA levels)'},
        ],
        'url': 'https://nacte.go.tz/',
    },
}

_LEVEL_LABELS = {
    'primary': 'Primary School (Shule ya Msingi)',
    'ordinary': 'Ordinary Level Secondary (Sekondari)',
    'advanced': 'Advanced Level Secondary (Sekondari)',
    'technical': 'Technical / VETA (Ufundi)',
}

_LEVEL_SCHOOL_LABELS = {
    'primary': 'Primary School',
    'ordinary': 'Ordinary Level',
    'advanced': 'Advanced Level',
    'technical': 'Technical School / VETA College',
}


def notes_library_view(request):
    """Maktaba ya Notes na Past Papers — notes kamili kwa levels zote + papers."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:notes_library')}")

    school_level = teacher.school.level if teacher and teacher.school else ''
    teacher_edu_level = 'ordinary'
    if school_level:
        sl = school_level.lower()
        if 'primary' in sl:
            teacher_edu_level = 'primary'
        elif 'advanced' in sl or 'a level' in sl:
            teacher_edu_level = 'advanced'
        elif 'technical' in sl or 'veta' in sl:
            teacher_edu_level = 'technical'

    # Levels + their classes (Standard 1-7, Form 1-4, Form 5-6, VETA grades)
    _level_code_map = {
        'Primary': 'primary',
        'Ordinary Level': 'ordinary',
        'Advanced Level': 'advanced',
        'Technical / VETA': 'technical',
    }
    level_classes = []
    _cls_by_level = _cached_level_classes()
    _lvl_by_id = {lvl.id: lvl for lvl in _cached_education_levels()}
    for el in sorted(_lvl_by_id.values(), key=lambda l: l.order):
        classes = _cls_by_level.get(el.id, [])
        level_classes.append({
            'code': _level_code_map.get(el.name, 'ordinary'),
            'label': el.name,
            'classes': [{'name': c['name']} for c in classes],
        })

    # Subjects per level (82 total: 11 primary, 19 secondary, 16 advanced, 36 VETA)
    subjects_by_level = _cached_subjects_by_level()

    notes = LessonNote.objects.filter(teacher=teacher).order_by('-created_at')[:100]
    today = timezone.now().date()
    notes_qs = LessonNote.objects.filter(teacher=teacher)
    stats = {
        'total': notes_qs.count(),
        'today': notes_qs.filter(created_at__date=today).count(),
        'week': notes_qs.filter(created_at__date__gte=today - timedelta(days=7)).count(),
        'month': notes_qs.filter(created_at__date__gte=today.replace(day=1)).count(),
    }

    return render(request, 'curriculum/notes_library.html', {
        'teacher': teacher,
        'teacher_edu_level': teacher_edu_level,
        'level_classes': level_classes,
        'subjects_by_level': subjects_by_level,
        'necta_links': NECTA_LIBRARY_LINKS,
        'notes': notes,
        'stats': stats,
        'today': today,
        'teacher_name': teacher.full_name if teacher else '',
        'lib_counts': {
            'books': Textbook.objects.filter(is_active=True).count(),
            'papers': PastPaper.objects.filter(is_active=True).count(),
            'schemes': MarkingScheme.objects.count(),
            'notes': notes_qs.count(),
        },
    })


def ajax_notes_library_topics(request):
    """Topics kwa somo+darasa kutoka TIE syllabus DB (fallback: AI list)."""
    subject_id = request.GET.get('subject_id')
    class_name = (request.GET.get('class_name') or '').strip()
    if not subject_id or not class_name:
        return JsonResponse({'success': False, 'error': 'subject_id na class_name vinahitajika'}, status=400)

    topics = SubjectTopic.objects.filter(
        subject_id=subject_id, class_name__iexact=class_name
    ).order_by('order').values('id', 'name')
    if not topics.exists():
        for w in class_name.split():
            if w.isdigit():
                topics = SubjectTopic.objects.filter(
                    subject_id=subject_id, class_name__icontains=w
                ).order_by('order').values('id', 'name')
                break
    if topics.exists():
        return JsonResponse({'success': True, 'topics': list(topics), 'source': 'database'})

    # Fallback: AI topic list
    subj = Subject.objects.filter(id=subject_id).first()
    topic_names = []
    if subj and client is not None:
        try:
            ai_prompt = (f"List the 8-12 main topics for {subj.name} {class_name} "
                         f"(Tanzanian TIE syllabus{' technical/vocational' if subj.level == 'technical' else ''}). "
                         "Return as a comma-separated list. No numbers. No extra text.")
            ai_resp = client.models.generate_content(model=model_name, contents=ai_prompt)
            topic_names = [t.strip() for t in ai_resp.text.replace('\n', ',').split(',') if t.strip() and len(t.strip()) > 3]
        except Exception:
            pass
    if topic_names:
        return JsonResponse({'success': True, 'topics': [{'id': None, 'name': t} for t in topic_names], 'source': 'ai'})
    return JsonResponse({'success': False, 'error': 'Hakuna topics zilizopatikana'}, status=404)


def ajax_notes_library_syllabus(request):
    """NEW SYLLABUS: topics + subtopics kamili za mtaala mpya kutoka DB
    (SubjectTopic/TopicSubtopic) kwa somo + darasa — hakuna AI, data halisi ya TIE."""
    subject_id = request.GET.get('subject_id') or ''
    class_name = (request.GET.get('class_name') or '').strip()
    if not subject_id or not class_name:
        return JsonResponse({'success': False, 'error': 'subject_id na class_name vinahitajika'}, status=400)

    topics = SubjectTopic.objects.filter(subject_id=subject_id, class_name__iexact=class_name).order_by('order')
    if not topics.exists():
        for w in class_name.split():
            if w.isdigit():
                topics = SubjectTopic.objects.filter(subject_id=subject_id, class_name__icontains=w).order_by('order')
                break

    result = []
    for t in topics.select_related('subject'):
        subs = list(t.subtopics.all().order_by('order').values_list('name', flat=True))
        result.append({'id': t.id, 'name': t.name, 'subtopics': subs})
    if result:
        return JsonResponse({'success': True, 'topics': result, 'source': 'database', 'total': len(result)})
    return JsonResponse({'success': False, 'error': 'Hakuna topics za mtaala mpya kwa somo/darasa hili kwenye database'}, status=404)


def _pdf_excerpt_for_topic(file_field, topic, subtopic='', max_chars=14000, max_pages=60):
    """Tengua maandishi ya PDF karibu na topic (kwa kumpa AI chanzo halisi).

    Inatafuta kurasa zenye maneno ya topic; kama hakuna — kurasa za mwanzo
    (overview/contents). Rudisha '' kama PDF haisomeki.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return ''
    try:
        data = file_field.read()
        pdf = pdfium.PdfDocument(BytesIO(data))
        try:
            words = [w.lower() for w in re.split(r'[^A-Za-z]+', (topic or '') + ' ' + (subtopic or ''))
                     if len(w) >= 5]
            hit_pages, head_text = [], []
            for i in range(min(max_pages, len(pdf))):
                try:
                    page = pdf[i]
                    txt = page.get_textpage().get_text_range() or ''
                except Exception:  # noqa: BLE001
                    continue
                flat = re.sub(r'\s+', ' ', txt).strip()
                if not flat:
                    continue
                if i < 6:
                    head_text.append(flat)
                if words and sum(w in flat.lower() for w in words) >= max(1, len(words) // 3):
                    hit_pages.append(flat)
                if len(' '.join(hit_pages)) >= max_chars:
                    break
            text = ' '.join(hit_pages) if hit_pages else ' '.join(head_text)
            return text[:max_chars]
        finally:
            pdf.close()
    except Exception:  # noqa: BLE001
        return ''


def _gather_reference_text(subject_name, class_name, level, topic, subtopic=''):
    """Tafuta kitabu/notes halisi (mfumoni) inayolingana na somo+darasa+topic.

    Chanzo: ScrapedMaterial (Maktaba — vitabu/notes zilizochotwa) kwanza,
    kisha Textbook (uploads/TIE zilizo na PDF mfumoni).
    Rudisha (title, excerpt) au ('', '') kama hakuna kilichopatikana.
    """
    from field_app.models import ScrapedMaterial

    subj = Subject.objects.filter(name__iexact=subject_name).first() if subject_name else None

    def _sm_query(mtype):
        qs = (ScrapedMaterial.objects
              .filter(published=True, material_type=mtype)
              .exclude(file=''))
        if class_name:
            qs = qs.filter(class_name__iexact=class_name)
        if level:
            qs = qs.filter(Q(education_level=level) | Q(education_level=''))
        if subj:
            qs = qs.filter(Q(subject_id=subj.id) | Q(subject_name__iexact=subj.name))
        return list(qs.order_by('-pages')[:8])

    # Vitabu kwanza (kitabu ni chanzo bora kuliko notes), kisha notes
    first_notes_hit = None
    for m in _sm_query('book') + _sm_query('notes'):
        excerpt = _pdf_excerpt_for_topic(m.file, topic, subtopic)
        if excerpt and len(excerpt) > 600:
            if m.material_type == 'book':
                return m.title, excerpt
            if first_notes_hit is None:
                first_notes_hit = (m.title, excerpt)
    if first_notes_hit:
        return first_notes_hit

    # Textbook zilizopakiwa (file mfumoni) — uploads za walimu / TIE
    try:
        tb = Textbook.objects.filter(is_active=True).exclude(file='')
        if level:
            tb = tb.filter(education_level=level)
        if class_name:
            tb = tb.filter(class_level__name__iexact=class_name)
        if subj:
            tb = tb.filter(Q(subject_id=subj.id) | Q(subject__isnull=True))
        for b in tb.order_by('-id')[:6]:
            excerpt = _pdf_excerpt_for_topic(b.file, topic, subtopic)
            if excerpt and len(excerpt) > 600:
                return b.title, excerpt
    except Exception:  # noqa: BLE001
        pass
    return '', ''


def ajax_generate_full_notes(request):
    """Generate COMPLETE textbook-style notes (international structure) for ANY
    level/class/subject/topic — no lesson plan needed.

    Structure (TIE content + Cambridge IGCSE organization):
      Overview → Key Terms → Content Sections → Worked Examples → Key Points →
      Exam Tips → Practice Questions → Summary.
    Robust against partial output: high token budget + auto-retry + validation.
    """
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki'}, status=503)
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'success': False, 'error': 'Data si sahihi'}, status=400)

    level = (data.get('level') or 'ordinary').strip()
    class_name = (data.get('class_name') or '').strip()
    subject_id = data.get('subject_id') or ''
    subject_name = (data.get('subject') or '').strip()
    topic = (data.get('topic') or '').strip()
    subtopic = (data.get('subtopic') or '').strip()
    language = (data.get('language') or 'auto').strip()
    force_regenerate = bool(data.get('force_regenerate', False))

    if not (class_name and subject_name and topic):
        return JsonResponse({'success': False, 'error': 'Darasa, somo na topic zinahitajika'}, status=400)

    # ── Reuse cached notes (instant) unless force_regenerate ──
    if not force_regenerate:
        try:
            import hashlib as _hl
            _cache_key = 'notes:' + _hl.md5(json.dumps({
                'lvl': level, 'cls': class_name, 'subj': subject_name,
                'top': topic, 'sub': subtopic, 'lang': language,
            }, sort_keys=True).encode()).hexdigest()
            _cached = cache.get(_cache_key)
            if _cached and isinstance(_cached, dict) and _cached.get('note_data'):
                return JsonResponse({
                    'success': True,
                    'note_id': _cached.get('note_id'),
                    'note_data': _cached['note_data'],
                    'note_html': _cached.get('note_html', ''),
                    'lang': _cached.get('lang', 'en'),
                    'cached': True,
                })
        except Exception as _ce:
            logger.warning(f"[Notes] cache lookup failed: {_ce}")

    if not subject_id:
        subj_obj = Subject.objects.filter(name__iexact=subject_name).first()
        subject_id = subj_obj.id if subj_obj else ''
    if not subtopic and subject_id:
        topic_row = (
            SubjectTopic.objects.filter(
                subject_id=subject_id, class_name__iexact=class_name, name__iexact=topic
            ).first()
            or SubjectTopic.objects.filter(subject_id=subject_id, name__iexact=topic).first()
        )
        if topic_row:
            first_sub = TopicSubtopic.objects.filter(topic=topic_row).order_by('order').first()
            if first_sub:
                subtopic = first_sub.name

    level_label = _LEVEL_LABELS.get(level, level)
    sw = _is_kiswahili_mode(language, subject_name, _LEVEL_SCHOOL_LABELS.get(level, ''))
    lang_instr = ("Write ALL content in KISWAHILI (Swahili) except technical terms."
                  if sw else "Write ALL content in ENGLISH.")

    # KITABU KAMA CHANZO: tugue maandishi ya kitabu/notes halisi inayolingana
    # na somo+darasa (Maktaba/uploads) ili AI itumie chanzo halisi, si akili tu
    ref_title, ref_text = _gather_reference_text(
        subject_name, class_name, level, topic, subtopic)
    ref_block = ''
    if ref_text:
        ref_block = f"""SOURCE MATERIAL — EXCERPT FROM "{ref_title}" (kitabu/notes halisi za kisomo hiki):
<excerpt>
{ref_text}
</excerpt>
Use this source as your PRIMARY teaching reference: follow its syllabus coverage, definitions, notation and worked examples for this topic. Rewrite everything in your own teacher voice — do NOT copy passages word-for-word.

"""

    prompt = f"""You are Mwalimu — a Tanzanian secondary school teacher with 15+ years of classroom experience at a government school. Tonight, after classes, you are writing notes for this topic in your own exercise book, BY HAND, the way you always do — for your students and for any colleague who might borrow the book to teach your class.

HOW A REAL TEACHER'S HANDWRITTEN NOTES LOOK:
- Flowing paragraphs, written like you're THINKING ALOUD on paper — not corporate bullet spam.
- FULL SUBSTANCE ("nyamanyama"): actual definitions, real numbers, worked calculations, dates, names, places. NEVER vague filler like "it is important to note that..." — every sentence must TEACH something.
- Concrete Tanzanian examples from daily life (Kariakoo market, maziwa ya Tanga, samaki wa Mwanza, NMB/CRDB accounts, mlima Kilimanjaro, SGR Dar–Morogoro, VMTT/MITV, Tanesco bills, NECTA past questions).
- You write what you tell students in class: "hapa wanafunzi wengi hupotosha...", "kwenye mtihani wa NECTA hii swali huja mara kwa mara...", "kesho nitawaonyesha jaribio la..."
- Natural language mixing like real Tanzanian teachers use (Kiswahili + English terms as spoken in staffroom) — follow the language instruction below for the base language.
- Underlined key terms (write them in CAPITALS to show they'd be underlined by hand), arrows like ->, and simple hand-drawn style explanations ("chora mchoro: ...").
- Personal teaching notes to yourself at the end of sections ("Nikumbuke: ...").

LEVEL: {level_label}
CLASS: {class_name}
SUBJECT: {subject_name}
TOPIC: {topic}
SUBTOPIC: {subtopic or 'N/A'}

{ref_block}{lang_instr}

Write the COMPLETE notes you would actually prepare for this class — so full that a colleague could teach from your book without asking you anything. Cover the WHOLE topic per the current Tanzanian syllabus/curriculum with real teaching depth.

Return ONLY valid JSON with EXACTLY this structure:
{{
  "title": "Topic — Subject, Class (Lesson Notes)",
  "overview": "2-3 paragraphs (5-7 sentences each) written in your teacher voice: what this topic is, why it matters for real life and exams, what your students already know, where they struggle. Concrete, not generic.",
  "key_terms": [
    {{"term": "TERM", "definition": "Definition exactly as you'd write it under the term — 1-3 sentences WITH a quick example or context, not a dictionary line."}}
  ],
  "sections": [
    {{"heading": "1.0 Subtopic/Heading 1", "content": "3-5 paragraphs of handwritten-style teaching prose: explain step by step, use real numbers in calculations, give Tanzanian examples, note student mistakes ('wanafunzi wengi husema X — HIYO NI MAKOSA, sahihi ni Y'), mention what NECTA asks from this part. Plain text, no markdown."}}
  ],
  "worked_examples": [
    {{"example": "A real exam-style example WITH actual numbers from Tanzanian context", "solution": "Complete step-by-step solution, every step shown like writing on the board, final answer stated clearly (sometimes with units)"}}
  ],
  "key_points": [
    "1. Concept — the exact explanation you'd want students to copy in their books, short but with substance"
  ],
  "exam_tips": [
    "Tip written as teacher-to-student advice: 'Kwenye NECTA hii swali huja kama...' / common wrong answers and why they're wrong"
  ],
  "practice_questions": [
    {{"question": "Question with real numbers/context (NECTA/FTNA/mock style)", "answer": "Model answer worked out fully, 2-5 sentences or full working"}}
  ],
  "summary": "Final paragraph in your voice: what you covered, what to revise before next lesson, homework given."
}}

LENGTH REQUIREMENTS (MUST be met — notes must have NYAMANYAMA):
- overview: 2-3 paragraphs
- key_terms: at least 6 terms
- sections: at least 4 sections, each with 3-5 paragraphs of substance
- worked_examples: at least 2 with real numbers
- key_points: at least 8 items
- exam_tips: at least 4 tips
- practice_questions: at least 5 questions with fully worked answers
- summary: 1 paragraph

FORBIDDEN (these make notes sound like AI, not a teacher):
- Empty phrases: 'it is important to note', 'in conclusion', 'furthermore', 'moreover', 'delve'
- Vague statements without examples or numbers
- Perfectly parallel bullet lists with no prose between them
- Emojis

Do NOT truncate. Do NOT use placeholders like '...'. Every field must be complete.
Return ONLY valid JSON. No other text."""

    note_data = None
    for _attempt in range(2):
        if _attempt > 0:
            prompt += ("\n\nIMPORTANT: Your previous response was INCOMPLETE or TRUNCATED. "
                       "Produce the ENTIRE notes again \u2014 every field fully complete, "
                       "no placeholders, no empty arrays, no '...'.")
        response = client.models.generate_content(
            model=model_name, contents=prompt,
            config=GenerateContentConfig(max_output_tokens=32768),
        )
        response_text = response.text
        cleaned = re.sub(r'```(?:json)?\s*', '', response_text)
        cleaned = re.sub(r'```\s*', '', cleaned).strip()
        start_idx = cleaned.find('{')
        end_idx = cleaned.rfind('}')
        note_data = None
        if start_idx != -1 and end_idx != -1:
            json_str = cleaned[start_idx:end_idx + 1]
            try:
                note_data = json.loads(json_str)
            except json.JSONDecodeError:
                try:
                    note_data = json.loads(_sanitize_json_control_chars(json_str))
                except json.JSONDecodeError:
                    note_data = None
        if note_data:
            _ok = (len(note_data.get('sections', []) or []) >= 2
                   and len(note_data.get('key_points', []) or []) >= 4
                   and len(note_data.get('practice_questions', []) or []) >= 3)
            if _ok:
                break
            note_data = None

    if not note_data:
        return JsonResponse({'success': False, 'error': 'AI ilishindwa kuzalisha notes kamili. Jaribu tena.'}, status=422)

    # Build notebook-style text for the saved LessonNote
    # (mtindo wa daftari la mwalimu — vichwa navyo mstari mmoja chini, hakuna
    #  emojis wala '=====' zinazoonekana kama AI)
    parts = []
    parts.append(note_data.get('title', f'{topic} \u2014 {subject_name}'))
    parts.append(f"Level: {level_label} | Class: {class_name} | Subject: {subject_name} | Topic: {topic}")
    if subtopic:
        parts.append(f"Subtopic: {subtopic}")
    parts.append('')

    def _hd(txt):
        parts.append(txt)
        parts.append('-' * len(txt))

    # Vichwa vya sehemu — Kiswahili kwa primary/Kiswahili-mode,
    # English kwa O-Level/A-Level (isipokuwa somo la Kiswahili)
    if sw:
        _H = {1: '1. UTANGULIZI', 2: '2. MANENO MUHIMU', 3: '3. MAELEZO KAMILI',
              4: '4. MIFANO ILIYOFANYIWA KAZI', 5: '5. NUKTA MUHIMU',
              6: '6. USHAURI WA MITIHANI', 7: '7. MASWALI YA MAZOEZI', 8: '8. MUHTASARI'}
        _ex_lbl, _sol_lbl, _q_lbl, _a_lbl = 'Mfano', 'Suluhisho', 'Swali', 'Jibu'
    else:
        _H = {1: '1. INTRODUCTION', 2: '2. KEY TERMS', 3: '3. MAIN CONTENT',
              4: '4. WORKED EXAMPLES', 5: '5. KEY POINTS',
              6: '6. EXAM TIPS', 7: '7. PRACTICE QUESTIONS', 8: '8. SUMMARY'}
        _ex_lbl, _sol_lbl, _q_lbl, _a_lbl = 'Example', 'Solution', 'Question', 'Answer'

    _hd(_H[1])
    parts.append(str(note_data.get('overview', '')))
    parts.append('')

    kt = note_data.get('key_terms', []) or []
    if kt:
        _hd(_H[2])
        for k in kt:
            parts.append(f"- {k.get('term', '')}: {k.get('definition', '')}")
        parts.append('')

    sections = note_data.get('sections', []) or []
    if sections:
        _hd(_H[3])
        for s in sections:
            parts.append('')
            parts.append(str(s.get('heading', '')))
            parts.append(str(s.get('content', '')))
        parts.append('')

    we = note_data.get('worked_examples', []) or []
    if we:
        _hd(_H[4])
        for ex in we:
            parts.append('')
            parts.append(f"{_ex_lbl}: {ex.get('example', '')}")
            parts.append(f"{_sol_lbl}: {ex.get('solution', '')}")
        parts.append('')

    kps = note_data.get('key_points', []) or []
    if kps:
        _hd(_H[5])
        for kp in kps:
            parts.append(f"  - {kp}")
        parts.append('')

    et = note_data.get('exam_tips', []) or []
    if et:
        _hd(_H[6])
        for t in et:
            parts.append(f"  - {t}")
        parts.append('')

    pq = note_data.get('practice_questions', []) or []
    if pq:
        _hd(_H[7])
        for i, q in enumerate(pq, 1):
            parts.append('')
            parts.append(f"{_q_lbl} {i}: {q.get('question', '')}")
            parts.append(f"{_a_lbl}: {q.get('answer', '')}")
        parts.append('')

    _hd(_H[8])
    parts.append(str(note_data.get('summary', '')))
    parts.append('')
    note_content = '\n'.join(parts)

    note = LessonNote.objects.create(
        teacher=teacher,
        teacher_name=teacher.full_name,
        school=teacher.school if teacher.school else None,
        school_name=teacher.school.name if teacher.school else '',
        education_level=level,
        class_name=class_name,
        subject=subject_name,
        topic=topic,
        content=note_content,
    )

    # ── Cache the result for instant reuse ──
    try:
        import hashlib as _hl
        _cache_key = 'notes:' + _hl.md5(json.dumps({
            'lvl': level, 'cls': class_name, 'subj': subject_name,
            'top': topic, 'sub': subtopic, 'lang': language,
        }, sort_keys=True).encode()).hexdigest()
        cache.set(_cache_key, {
            'note_id': note.id,
            'note_data': note_data,
            'note_html': note_content,
            'lang': 'sw' if sw else 'en',
        }, 60 * 60 * 24 * 7)
    except Exception:
        pass

    return JsonResponse({
        'success': True,
        'note_id': note.id,
        'note_data': note_data,
        'note_html': note_content,
        'lang': 'sw' if sw else 'en',
        'created': note.created_at.isoformat(),
    })


def download_note_pdf(request):
    """Export a saved LessonNote as a clean textbook-style PDF."""
    if request.method != 'POST':
        return HttpResponse("Invalid request", status=400)
    try:
        data = json.loads(request.body)
        note_id = data.get('note_id')
        teacher = get_tlm_teacher(request)
        if not teacher:
            return HttpResponse("Unauthorized", status=401)
        note = LessonNote.objects.get(id=note_id, teacher=teacher)
    except Exception:
        return HttpResponse("Note haipatikani", status=404)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=45, leftMargin=45, topMargin=45, bottomMargin=40)
    _title_s = ParagraphStyle('nt', fontName='Helvetica-Bold', fontSize=15, leading=19,
                              textColor=colors.HexColor('#0A2B5E'), alignment=1, spaceAfter=6)
    _meta_s = ParagraphStyle('nm', fontName='Helvetica', fontSize=9, leading=13,
                             textColor=colors.HexColor('#555555'), alignment=1, spaceAfter=8)
    _hdr_s = ParagraphStyle('nh', fontName='Helvetica-Bold', fontSize=11, leading=15,
                            textColor=colors.HexColor('#C8900A'), spaceBefore=10, spaceAfter=4)
    _nrm_s = ParagraphStyle('nn', fontName='Helvetica', fontSize=9.5, leading=13.5, spaceAfter=4)

    def _esc(s):
        """Escape XML-special chars so reportlab Paragraph doesn't choke on
        notes containing & < > (e.g. 'Teaching & Learning')."""
        return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))

    story = []
    story.append(Paragraph(_esc(f"{note.topic or 'Lesson Notes'} \u2014 {note.subject or ''}"), _title_s))
    story.append(Paragraph(_esc(f"{note.class_name or ''} | {note.get_education_level_display()}"), _meta_s))
    story.append(HRFlowable(width='100%', thickness=1.5, color=colors.HexColor('#C8900A'), spaceAfter=8))

    # Headers za notes zote (Kiswahili + English, full-notes + from-lesson-plan)
    _labels = (
        '1. UTANGULIZI', '1. INTRODUCTION', '1. OVERVIEW', '1. MUHTASARI', '1. SUMMARY',
        '2. MANENO MUHIMU', '2. KEY TERMS', '2. NUKTA MUHIMU', '2. KEY POINTS',
        '3. MAELEZO KAMILI', '3. MAIN CONTENT', '3. MBINU ZA UFUNDISHAJI', '3. TEACHING METHODS',
        '4. MIFANO ILIYOFANYIWA KAZI', '4. WORKED EXAMPLES',
        '4. TATHMINI — MASWALI NA MAJIBU', '4. ASSESSMENT — QUESTIONS & ANSWERS',
        '5. NUKTA MUHIMU', '5. KEY POINTS', '5. MWONGOZO', '5. CONCLUSION',
        '6. USHAURI WA MITIHANI', '6. EXAM TIPS',
        '7. MASWALI YA MAZOEZI', '7. PRACTICE QUESTIONS', '7. PRACTICE',
        '8. MUHTASARI', '8. SUMMARY',
    )
    for raw_line in (note.content or '').split('\n'):
        line = raw_line.strip()
        if not line:
            story.append(Spacer(1, 4))
        elif line.startswith('=' * 5):
            story.append(HRFlowable(width='100%', thickness=0.8, color=colors.HexColor('#9BAAC4'),
                                    spaceBefore=6, spaceAfter=6))
        elif line.startswith('###'):
            story.append(Paragraph(_esc(line[3:].strip()), _hdr_s))
        elif any(line.startswith(l) for l in _labels):
            story.append(Paragraph(_esc(line), _hdr_s))
        else:
            story.append(Paragraph(_esc(line), _nrm_s))
    doc.build(story)
    buffer.seek(0)
    safe_name = f"Notes_{note.subject or 'Notes'}_{note.topic or ''}".replace(' ', '_')
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.pdf"'
    return response


def _paper_matches_class(paper_class, selected_class):
    """Past paper class inaweza kuwa 'Form 4', 'Form 1-4' au 'Standard 7'.
    Matches exact name, or a numeric range (Form 1-4) against the selected
    class's form/standard number."""
    if not selected_class or not paper_class:
        return True
    if paper_class.lower() == selected_class.lower():
        return True
    sel_digits = [int(d) for d in re.findall(r'\d+', selected_class)]
    if not sel_digits:
        return False
    paper_digits = [int(d) for d in re.findall(r'\d+', paper_class)]
    if not paper_digits:
        return False
    if len(paper_digits) >= 2:  # range kama 'Form 1-4'
        lo, hi = min(paper_digits), max(paper_digits)
        return any(lo <= d <= hi for d in sel_digits)
    return any(d in sel_digits for d in paper_digits)


def ajax_past_papers(request):
    """Past papers HALISI kwenye database (seeded TETEA links) kwa level + darasa.
    Kila paper ina buttons za kufungua PDF na kuzalisha Marking Scheme (AI)."""
    level = (request.GET.get('level') or 'ordinary').strip()
    class_name = (request.GET.get('class_name') or '').strip()
    subject = (request.GET.get('subject') or '').strip()

    qs = list(PastPaper.objects.filter(education_level=level, is_active=True))
    if class_name:
        qs = [p for p in qs if _paper_matches_class(p.class_name, class_name)]
    if subject:
        qs = [p for p in qs if (p.subject_name or '').lower() == subject.lower()]

    papers = []
    mat_base = reverse('curriculum:notes_library_material_file')
    for p in sorted(qs, key=lambda x: (x.subject_name or '', x.year or 0), reverse=True):
        existing = p.marking_schemes.order_by('-created_at').first()
        papers.append({
            'id': p.id,
            'title': p.title,
            'code': p.exam_code,
            'subject': p.subject_name or (p.subject.name if p.subject else ''),
            'class_name': p.class_name,
            'year': p.year,
            'url': p.url,
            'source': p.source,
            'marking_scheme_url': p.marking_scheme_url,
            'has_scheme': bool(existing),
            'scheme_id': existing.id if existing else None,
            # PDF inapakuliwa MFINAMO (mfumo wetu) — hakuna redirect ya nje
            'material_url': f"{mat_base}?pp={p.id}",
        })

    info = NECTA_LIBRARY_LINKS.get(level, NECTA_LIBRARY_LINKS['ordinary'])
    return JsonResponse({
        'success': True,
        'level': level,
        'label': info['label'],
        'papers': papers,
    })


def ajax_notes_library_books(request):
    """Vitabu halisi (uploaded/system) kwa level + darasa (+ subject hiari).
    TLM-session based (sawa na kurasa nyingine za Maktaba).

    Vitabu VYOTE vina "download_url" ya mfumo ndani — hakuna kufunguliwa
    kwenye site za nje (TIE/TETEA). Pia: vitabu vilivyochotwa automatic
    (Maktaba) vinaongezwa hapa chini.
    """
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)
    level = (request.GET.get('level') or 'ordinary').strip()
    class_name = (request.GET.get('class_name') or '').strip()
    subject_id = request.GET.get('subject_id') or ''
    qs = Textbook.objects.filter(education_level=level, is_active=True)
    if class_name:
        qs = qs.filter(class_level__name__iexact=class_name)
    if subject_id:
        qs = qs.filter(subject_id=subject_id)
    # Links za ol.tie.go.tz zimekufa (SPA) — zisizo na PDF mfumoni hazionekani
    qs = qs.exclude(Q(file='') & Q(url__icontains='ol.tie.go.tz'))
    books = []
    for b in qs.order_by('-id'):
        books.append({
            'id': b.id,
            'title': b.title,
            'subject': b.subject.name if b.subject else '',
            'class_name': b.class_level.name if b.class_level else '',
            'publisher': b.publisher,
            'year': b.year,
            'description': b.description,
            'file_url': b.file.url if b.file else '',
            'url': b.url,
            'download_url': (reverse('curriculum:notes_library_textbook_file', args=[b.id])
                             if (b.file or b.url) else ''),
            'uploaded_by_me': request.user.is_authenticated and b.uploaded_by_id == request.user.id,
        })
    # Maktaba rasmi za darasa (subject=NULL) — ziweze kuonekana kwa kila somo,
    # hasa kama somo hilo halina kitabu maalum bado (fallback ya "madude ya kutosha").
    if subject_id and not books:
        lib_qs = Textbook.objects.filter(education_level=level, is_active=True, subject__isnull=True)
        if class_name:
            lib_qs = lib_qs.filter(class_level__name__iexact=class_name)
        lib_qs = lib_qs.exclude(Q(file='') & Q(url__icontains='ol.tie.go.tz'))
        for b in lib_qs.order_by('-id'):
            books.append({
                'id': b.id,
                'title': b.title,
                'subject': b.subject.name if b.subject else '',
                'class_name': b.class_level.name if b.class_level else '',
                'publisher': b.publisher,
                'year': b.year,
                'description': b.description,
                'file_url': b.file.url if b.file else '',
                'url': b.url,
                'download_url': (reverse('curriculum:notes_library_textbook_file', args=[b.id])
                                 if (b.file or b.url) else ''),
                'uploaded_by_me': request.user.is_authenticated and b.uploaded_by_id == request.user.id,
            })
    books.sort(key=lambda b: (b['uploaded_by_me'] is not True, -b['id']))

    # ── VITABU VILIVYPOCHOTWA AUTOMATIC (Maktaba) — PDF ziko mfumoni ──
    from field_app.models import ScrapedMaterial
    sm = ScrapedMaterial.objects.filter(published=True, material_type='book').exclude(file='')
    if class_name:
        sm = sm.filter(Q(class_name__iexact=class_name) | Q(class_name=''))
    if level:
        sm = sm.filter(Q(education_level=level) | Q(education_level=''))
    if subject_id and str(subject_id).isdigit():
        subj = Subject.objects.filter(id=subject_id).first()
        if subj:
            sm = sm.filter(Q(subject_id=subj.id) | Q(subject_name__iexact=subj.name))
    for m in sm.order_by('-pages')[:40]:
        books.append({
            'id': f"sm{m.id}",
            'title': m.title,
            'subject': m.subject_name,
            'class_name': m.class_name,
            'publisher': m.source.name if m.source else 'Maktaba',
            'year': None,
            'description': m.ai_summary or '',
            'file_url': '',
            'url': '',
            'scraped': True,
            'pages': m.pages,
            'size_mb': round((m.file_size or 0) / 1048576, 1),
            'download_url': f"{reverse('curriculum:notes_library_material_file')}?m={m.id}",
            'uploaded_by_me': False,
        })
    return JsonResponse({'success': True, 'books': books})


def ajax_upload_textbook(request):
    """Upload PDF (file) au link ya kitabu — inaonekana kwenye Maktaba ya Vitabu."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)
    title = (request.POST.get('title') or '').strip()[:200]
    level = (request.POST.get('education_level') or '').strip()
    subject_id = request.POST.get('subject_id') or ''
    class_name = (request.POST.get('class_name') or '').strip()
    url = (request.POST.get('url') or '').strip()
    description = (request.POST.get('description') or '').strip()
    file = request.FILES.get('file')
    if not title or level not in dict(Textbook.LEVEL_CHOICES):
        return JsonResponse({'success': False, 'error': 'Jina la kitabu na Level vinahitajika'}, status=400)
    if not file and not url:
        return JsonResponse({'success': False, 'error': 'Weka PDF (file) au link ya kitabu — angalau moja'}, status=400)
    if file:
        if not file.name.lower().endswith('.pdf'):
            return JsonResponse({'success': False, 'error': 'File lazima iwe PDF'}, status=400)
        if file.size > 100 * 1024 * 1024:
            return JsonResponse({'success': False, 'error': 'PDF ni kubwa sana (max 100MB)'}, status=400)
    if subject_id and not (str(subject_id).isdigit() and Subject.objects.filter(id=subject_id).exists()):
        subject_id = ''
    if url and not (url.startswith('http://') or url.startswith('https://')):
        return JsonResponse({'success': False, 'error': 'Link lazima ianze na http:// au https://'}, status=400)
    class_level = ClassLevel.objects.filter(name__iexact=class_name).first() if class_name else None
    tb = Textbook(
        title=title,
        education_level=level,
        subject_id=subject_id or None,
        class_level=class_level,
        url=url,
        description=description,
        file=file,
        publisher='Uploaded',
        uploaded_by=request.user if request.user.is_authenticated else None,
    )
    # Link bila file: jaribu kupakua PDF ya link MARA MOJA — kitabu kiwe mfumoni,
    # ili mtumiaji asipelekwe site ya nje kabla ya kupata PDF.
    if url and not file:
        try:
            from django.core.files.base import ContentFile
            from field_app.materials_importer import download_file
            data, _err = download_file(url)
            if data is not None:
                fname = re.sub(r'[^A-Za-z0-9._ -]', '', title)[:80] or 'kitabu'
                if not fname.lower().endswith('.pdf'):
                    fname += '.pdf'
                tb.file.save(fname, ContentFile(data), save=False)
        except Exception:  # noqa: BLE001
            pass
    tb.save()
    return JsonResponse({
        'success': True,
        'book': {
            'id': tb.id,
            'title': tb.title,
            'file_url': tb.file.url if tb.file else '',
            'url': tb.url,
        },
    })


def ajax_delete_textbook(request):
    """Futa kitabu (mwenye kuupload au superuser)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)
    book_id = request.POST.get('book_id') or ''
    if not str(book_id).isdigit():
        return JsonResponse({'success': False, 'error': 'book_id is invalid'}, status=400)
    tb = get_object_or_404(Textbook, id=book_id)
    if tb.uploaded_by_id and tb.uploaded_by_id != request.user.id and not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Huwezi kufuta kitabu cha mwalimu mwingine'}, status=403)
    tb.delete()
    return JsonResponse({'success': True})


# =============================================================================
# MAKTABA — KUPAKUA MFINAMO (in-system, hakuna redirect za nje)
# =============================================================================

def _tlm_or_staff(request):
    """TLM teacher session AU Django login — kwa endpoints za Maktaba ya TLM."""
    return get_tlm_teacher(request) is not None or request.user.is_authenticated


def notes_library_material_file(request):
    """Pakua PDF ya material ya Maktaba MFINAMO — ?m=<id> au ?pp=<past_paper_id>.

    - ?m=: ScrapedMaterial (faili ikiwapo storage; kama haipo inachotwa mara hii).
    - ?pp=: PastPaper — inatafuta ScrapedMaterial ya URL hiyo; kama haipo,
      inaunda mpya na kupakua PDF ya paper papohapo (mfumo ndani).
    Mtumiaji hapelekwi kamwe kwenye site za nje.
    """
    if not _tlm_or_staff(request):
        return HttpResponse('Jisajili kwanza', status=401)
    from field_app.models import ScrapedMaterial

    mat = None
    m_id = request.GET.get('m') or ''
    pp_id = request.GET.get('pp') or ''

    if str(pp_id).isdigit():
        pp = PastPaper.objects.filter(id=pp_id, is_active=True).first()
        if not pp:
            return HttpResponse('Past paper haipatikani.', status=404)
        mat = ScrapedMaterial.objects.filter(original_url=pp.url).first()
        if mat is None:
            # Unda material ya paper hii — download + rules classify (hakuna AI)
            import hashlib
            from django.core.files.base import ContentFile
            from field_app.materials_importer import classify_by_rules, download_file, match_subject, pdf_first_pages_text
            data, err = download_file(pp.url)
            if data is None:
                return HttpResponse(f'PDF ya paper hii haipatikani ({err}).', status=502)
            # download ndefu inaweza kufunga connection ya DB (idle timeout)
            # — funga kabla ya save ili isave kwa connection mpya
            _db_conn.close()
            _, pages = pdf_first_pages_text(data)
            hints = classify_by_rules(pp.title or pp.url, '')
            subj, subj_name = match_subject(pp.subject_name or hints.get('subject_name') or '')
            mat = ScrapedMaterial(
                title=(pp.title or pp.exam_code or 'Past Paper')[:300],
                original_url=pp.url,
                file_size=len(data),
                pages=pages,
                content_hash=hashlib.sha256(data).hexdigest(),
                material_type='exam',
                education_level=pp.education_level,
                class_name=pp.class_name,
                subject=pp.subject or subj,
                subject_name=pp.subject_name or subj_name,
                classified_by='rules',
            )
            fname = re.sub(r'[^A-Za-z0-9._ -]', '', mat.title)[:80] or 'paper'
            if not fname.lower().endswith('.pdf'):
                fname += '.pdf'
            mat.file.save(fname, ContentFile(data), save=False)
            mat.save()
    elif str(m_id).isdigit():
        mat = ScrapedMaterial.objects.filter(id=int(m_id), published=True).first()
        if mat is None:
            return HttpResponse('Material haipatikani.', status=404)
    else:
        return HttpResponse('m au pp inahitajika', status=400)

    # Faili ikiwapo storage — itumike moja kwa moja; ikiwapo imepotea, chota mara hii
    if not mat.file or not mat.file.storage.exists(mat.file.name):
        if not mat.original_url:
            return HttpResponse('Faili haipatikani kwenye server.', status=404)
        from django.core.files.base import ContentFile
        from field_app.materials_importer import download_file
        data, err = download_file(mat.original_url)
        if data is None:
            return HttpResponse(
                f'Faili ya chanzo haitoshi tena ({err}). Itachotwa upya na scheduler.',
                status=502)
        _db_conn.close()  # download ndefu — connection ya DB inaweza kuwa imekufa
        fname = re.sub(r'[^A-Za-z0-9._ -]', '', mat.title)[:80] or 'material'
        if not fname.lower().endswith('.pdf'):
            fname += '.pdf'
        mat.file.save(fname, ContentFile(data), save=False)
        if not mat.file_size:
            mat.file_size = len(data)
        mat.save()

    mat.downloads += 1
    mat.save(update_fields=['downloads'])
    return FileResponse(
        mat.file.open('rb'), as_attachment=True,
        filename=os.path.basename(mat.file.name) or 'material.pdf',
        content_type='application/pdf')


def notes_library_textbook_file(request, book_id):
    """Pakua PDF ya kitabu MFINAMO — Textbook ya uploads/TIE.

    Kitabu kikiwa na link tu (bila file), mfumo unapakua PDF kutoka link
    hiyo mara hii na kuihifadhi — mtumiaji hapelekwi site ya nje.
    """
    if not _tlm_or_staff(request):
        return HttpResponse('Jisajili kwanza', status=401)
    tb = Textbook.objects.filter(id=book_id, is_active=True).first()
    if not tb:
        return HttpResponse('Kitabu hakipatikani.', status=404)

    if (not tb.file or not tb.file.storage.exists(tb.file.name)) and tb.url:
        from django.core.files.base import ContentFile
        from field_app.materials_importer import download_file
        data, err = download_file(tb.url)
        if data is None:
            return HttpResponse(f'PDF ya kitabu hichi haipatikani ({err}).', status=502)
        _db_conn.close()  # download ndefu — connection ya DB inaweza kuwa imekufa
        fname = re.sub(r'[^A-Za-z0-9._ -]', '', tb.title)[:80] or 'kitabu'
        if not fname.lower().endswith('.pdf'):
            fname += '.pdf'
        tb.file.save(fname, ContentFile(data), save=False)
        tb.save(update_fields=['file'])

    if not tb.file or not tb.file.storage.exists(tb.file.name):
        return HttpResponse('Kitabu hiki hakina PDF kwenye mfumo.', status=404)
    return FileResponse(
        tb.file.open('rb'), as_attachment=True,
        filename=os.path.basename(tb.file.name) or 'kitabu.pdf',
        content_type='application/pdf')


# =============================================================================
# MAKTABA — Browse API (Vitabu / Notes / Past Papers / Marking Schemes)
# =============================================================================

def ajax_notes_library_notes(request):
    """Notes za mwalimu kwa level + darasa (browse kwenye Maktaba)."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)
    level = (request.GET.get('level') or '').strip()
    class_name = (request.GET.get('class_name') or '').strip()
    qs = LessonNote.objects.filter(teacher=teacher)
    if level:
        qs = qs.filter(education_level=level)
    if class_name:
        qs = qs.filter(class_name__iexact=class_name)
    notes = list(qs.order_by('-created_at')[:200].values(
        'id', 'education_level', 'class_name', 'subject', 'topic', 'created_at'
    ))
    return JsonResponse({'success': True, 'count': len(notes), 'notes': notes})


def _marking_scheme_prompt(level, class_name, subject_name, exam_code, year, topic):
    """Build the AI prompt for generating a NECTA-style marking scheme."""
    level_label = _LEVEL_LABELS.get(level, level or 'Tanzania')
    year_label = str(year) if year else 'Various years'
    scope = topic or 'Full syllabus'

    format_hint = {
        'PSLE': ('Section A: objective questions (1 mark each) covering all subjects tested; '
                 'short answers in Section B. Total 50 marks.'),
        'SFNA': ('Section A: 20 objective questions (1 mark each); Section B: short answers '
                 '(10 marks). Standard Four National Assessment format.'),
        'FTNA': ('Section A: 15 objective (10 MCQ + 5 matching, 15 marks); Section B: 7 short-answer '
                 'questions of 10 marks each (70 marks); 150 minutes.'),
        'CSEE': ('Section A: 15 objective (10 MCQ + 5 matching, 15 marks); Section B: 7 short-answer '
                 'of 10 marks each (70 marks); Section C: essay 15 marks; 150 minutes.'),
        'ACSEE': ('Section A: 20 objective (20 marks); Section B: 4 long-answer questions of 10 marks '
                  '(40 marks); Section C: 2 essay questions of 20 marks (answer one); 3 hours.'),
        'NVA': ('Practical/competence-based assessment: theory section plus practical tasks with '
                'marking points per competency.'),
        'NACTE': ('NTA-level assessment: multiple choice, short answer and applied questions per '
                  'learning outcome.'),
    }.get(exam_code) or ('Follow the standard NECTA format for this level: an objective section '
                          '(1 mark each), a short-answer section (10 marks each) and an '
                          'essay/application section where applicable.')

    return f"""You are a NECTA senior examiner writing the OFFICIAL MARKING SCHEME for a Tanzanian national examination paper.

EXAM PAPER: {subject_name} — {class_name}
EXAM CODE: {exam_code or 'N/A'}
LEVEL: {level_label}
CLASS: {class_name}
YEAR: {year_label}
TOPIC / SCOPE: {scope}

{format_hint}

Write the COMPLETE marking scheme a teacher would use to mark this exact paper — every question listed with a full model answer and marks. Use realistic, exam-style questions for {subject_name} at {class_name} level (Tanzanian TIE syllabus).

Return ONLY valid JSON with EXACTLY this structure:
{{
  "title": "Marking Scheme — {subject_name} ({year_label})",
  "overview": "1-2 paragraphs describing the paper structure and how marks are awarded.",
  "sections": [
    {{
      "heading": "SECTION A: Objective Questions (15 marks)",
      "items": [
        {{"q": "1. Question text...", "a": "Complete model answer with brief explanation", "marks": 1}}
      ]
    }},
    {{
      "heading": "SECTION B: Short Answer (70 marks)",
      "items": [
        {{"q": "7. Question text...", "a": "Complete model answer with marking breakdown (key points each worth marks)", "marks": 10}}
      ]
    }}
  ],
  "tips": ["Marker guidance / common student errors"],
  "summary": "Overall guidance on awarding marks and grade boundaries."
}}

REQUIREMENTS:
- Every question MUST have a COMPLETE model answer (no placeholders, no '...').
- Total marks per section must follow the real NECTA structure for {exam_code or 'this exam'}.
- Marking points should be numbered inside long answers (e.g., 'Key point 1 (3 marks)').
Do NOT truncate. Return ONLY valid JSON. No other text."""


def ajax_generate_marking_scheme(request):
    """Generate Marking Scheme (AI) kwa past paper iliyochaguliwa na mwalimu.
    Result imehifadhiwa kwenye MarkingScheme (content = JSON) na kurudishwa."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)
    if client is None:
        return JsonResponse({'success': False, 'error': 'AI haitumiki kwa sasa'}, status=503)
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)

    paper_id = request.POST.get('paper_id') or ''
    paper = None
    if paper_id and str(paper_id).isdigit():
        paper = PastPaper.objects.filter(id=paper_id).first()

    level = (request.POST.get('level') or '').strip()
    class_name = (request.POST.get('class_name') or '').strip()
    subject_name = (request.POST.get('subject_name') or '').strip()
    topic = (request.POST.get('topic') or '').strip()

    exam_code = ''
    year = ''
    if paper:
        level = paper.education_level or level
        class_name = paper.class_name or class_name
        subject_name = paper.subject_name or (paper.subject.name if paper.subject else '') or subject_name
        exam_code = paper.exam_code or ''
        year = paper.year
        if not topic:
            topic = f"{exam_code} {year}".strip() if exam_code else ''
    else:
        exam_code = (request.POST.get('exam_code') or '').strip()
        year = (request.POST.get('year') or '').strip()
        if not topic:
            topic = f"{exam_code} {year}".strip() if exam_code else ''

    if not (class_name and subject_name):
        return JsonResponse({'success': False, 'error': 'Darasa na somo zinahitajika'}, status=400)

    # ── Reuse cached marking scheme (instant) ──
    force_regenerate = False
    try:
        import hashlib as _hl
        _cache_key = 'ms:' + _hl.md5(json.dumps({
            'pid': paper_id, 'lvl': level, 'cls': class_name,
            'subj': subject_name, 'ec': exam_code, 'yr': year, 'top': topic,
        }, sort_keys=True).encode()).hexdigest()
        _cached = cache.get(_cache_key)
        if _cached and isinstance(_cached, dict) and _cached.get('content'):
            return JsonResponse({'success': True, 'scheme': _cached, 'cached': True})
    except Exception as _ce:
        logger.warning(f"[MS] cache lookup failed: {_ce}")

    prompt = _marking_scheme_prompt(level, class_name, subject_name, exam_code, year, topic)
    scheme_data = None
    for _attempt in range(2):
        if _attempt > 0:
            prompt += ("\n\nIMPORTANT: Your previous response was INCOMPLETE or TRUNCATED. "
                       "Produce the ENTIRE marking scheme again — every question fully answered, "
                       "no placeholders, no empty arrays.")
        try:
            response = client.models.generate_content(
                model=model_name, contents=prompt,
                config=GenerateContentConfig(max_output_tokens=32768),
            )
            cleaned = re.sub(r'```(?:json)?\s*', '', response.text)
            cleaned = re.sub(r'```\s*', '', cleaned).strip()
            start_idx = cleaned.find('{')
            end_idx = cleaned.rfind('}')
            if start_idx != -1 and end_idx != -1:
                json_str = cleaned[start_idx:end_idx + 1]
                try:
                    scheme_data = json.loads(json_str)
                except json.JSONDecodeError:
                    scheme_data = json.loads(_sanitize_json_control_chars(json_str))
        except Exception:
            scheme_data = None
        if scheme_data and scheme_data.get('sections'):
            break
        scheme_data = None

    if not scheme_data:
        return JsonResponse({'success': False, 'error': 'AI ilishindwa kuzalisha marking scheme. Jaribu tena.'}, status=422)

    scheme_title = scheme_data.get('title') or f"Marking Scheme — {subject_name} ({year or ''})"
    scheme_data['title'] = scheme_title
    scheme_data.setdefault('overview', '')
    scheme_data.setdefault('sections', [])
    scheme_data.setdefault('tips', [])
    scheme_data.setdefault('summary', '')

    ms = MarkingScheme.objects.create(
        past_paper=paper,
        education_level=level,
        class_name=class_name,
        subject_name=subject_name,
        topic=topic or scope_label(exam_code, year),
        exam_code=exam_code,
        content=json.dumps(scheme_data, ensure_ascii=False),
        source='ai',
        created_by=request.user if request.user.is_authenticated else None,
    )
    _scheme_payload = {
        'id': ms.id,
        'past_paper_id': ms.past_paper_id,
        'education_level': ms.education_level,
        'class_name': ms.class_name,
        'subject_name': ms.subject_name,
        'topic': ms.topic,
        'exam_code': ms.exam_code,
        'source': ms.source,
        'content': ms.content,
        'created_at': ms.created_at.strftime('%d %b %Y %H:%M'),
    }
    try:
        import hashlib as _hl
        _cache_key = 'ms:' + _hl.md5(json.dumps({
            'pid': paper_id, 'lvl': level, 'cls': class_name,
            'subj': subject_name, 'ec': exam_code, 'yr': year, 'top': topic,
        }, sort_keys=True).encode()).hexdigest()
        cache.set(_cache_key, _scheme_payload, 60 * 60 * 24 * 7)
    except Exception:
        pass
    return JsonResponse({
        'success': True,
        'scheme': {
            'id': ms.id,
            'past_paper_id': ms.past_paper_id,
            'education_level': ms.education_level,
            'class_name': ms.class_name,
            'subject_name': ms.subject_name,
            'topic': ms.topic,
            'exam_code': ms.exam_code,
            'source': ms.source,
            'content': ms.content,
            'created_at': ms.created_at.strftime('%d %b %Y %H:%M'),
        },
    })


def scope_label(exam_code, year):
    """Label ndogo kwa topic wakati hakuna topic maalumu."""
    bits = [b for b in [exam_code, year] if b]
    return ' '.join(bits) if bits else 'Full syllabus'


def ajax_list_marking_schemes(request):
    """Orodha ya marking schemes zilizogeneratwa kwa level/darasa/somo/paper."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return JsonResponse({'success': False, 'error': 'Jisajili kwanza'}, status=401)
    paper_id = request.GET.get('paper_id') or ''
    level = (request.GET.get('level') or '').strip()
    class_name = (request.GET.get('class_name') or '').strip()
    subject_name = (request.GET.get('subject_name') or '').strip()

    qs = MarkingScheme.objects.all()
    if paper_id and str(paper_id).isdigit():
        qs = qs.filter(past_paper_id=paper_id)
    if level:
        qs = qs.filter(education_level=level)
    if class_name:
        qs = qs.filter(class_name__iexact=class_name)
    if subject_name:
        qs = qs.filter(subject_name__iexact=subject_name)

    schemes = []
    for ms in qs.order_by('-created_at')[:100]:
        schemes.append({
            'id': ms.id,
            'past_paper_id': ms.past_paper_id,
            'education_level': ms.education_level,
            'class_name': ms.class_name,
            'subject_name': ms.subject_name,
            'topic': ms.topic,
            'exam_code': ms.exam_code,
            'source': ms.source,
            'content': ms.content,
            'created_at': ms.created_at.strftime('%d %b %Y %H:%M'),
        })
    return JsonResponse({'success': True, 'count': len(schemes), 'schemes': schemes})


def ajax_delete_marking_scheme(request):
    """Futa marking scheme (mwenye kuigenerate au superuser)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=400)
    scheme_id = request.POST.get('scheme_id') or ''
    if not str(scheme_id).isdigit():
        return JsonResponse({'success': False, 'error': 'scheme_id si sahihi'}, status=400)
    ms = get_object_or_404(MarkingScheme, id=scheme_id)
    if ms.created_by_id and ms.created_by_id != request.user.id and not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Huwezi kufuta scheme ya mwalimu mwingine'}, status=403)
    ms.delete()
    return JsonResponse({'success': True})


def download_marking_scheme_pdf(request, scheme_id):
    """Pakua Marking Scheme kama PDF (JSON structured au plain text)."""
    teacher = get_tlm_teacher(request)
    if not teacher:
        return redirect(f"{reverse('curriculum:teacher_register')}?next={reverse('curriculum:notes_library')}")
    ms = get_object_or_404(MarkingScheme, id=scheme_id)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=45, leftMargin=45, topMargin=45, bottomMargin=40)
    _t = ParagraphStyle('mt', fontName='Helvetica-Bold', fontSize=15, leading=19,
                        textColor=colors.HexColor('#0A2B5E'), alignment=1, spaceAfter=6)
    _m = ParagraphStyle('mm', fontName='Helvetica', fontSize=9, leading=13,
                        textColor=colors.HexColor('#555555'), alignment=1, spaceAfter=8)
    _h = ParagraphStyle('mh', fontName='Helvetica-Bold', fontSize=11, leading=15,
                        textColor=colors.HexColor('#C8900A'), spaceBefore=10, spaceAfter=4)
    _n = ParagraphStyle('mn', fontName='Helvetica', fontSize=9.5, leading=13.5, spaceAfter=4)
    _qa = ParagraphStyle('qa', fontName='Helvetica', fontSize=9.5, leading=13.5, spaceAfter=4,
                         leftIndent=10, borderColor=colors.HexColor('#E5E7EB'), borderWidth=0.6,
                         borderPadding=5, backColor=colors.HexColor('#F9FAFB'))

    def _esc(s):
        return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))

    story = []
    story.append(Paragraph(_esc(ms.subject_name or 'Marking Scheme'), _t))
    story.append(Paragraph(_esc(f"{ms.class_name or ''} | {ms.education_level or ''} | {ms.exam_code or ''} | {ms.topic or ''}"), _m))
    story.append(HRFlowable(width='100%', thickness=1.5, color=colors.HexColor('#C8900A'), spaceAfter=8))

    try:
        data = json.loads(ms.content)
    except (ValueError, TypeError):
        data = None

    if isinstance(data, dict) and data.get('sections'):
        story.append(Paragraph(_esc(data.get('overview') or ''), _n))
        for sec in data.get('sections', []):
            story.append(Paragraph(_esc(sec.get('heading') or ''), _h))
            for it in sec.get('items', []) or []:
                marks = it.get('marks')
                q_line = _esc(it.get('q') or '')
                if marks:
                    q_line += f" &nbsp;<b>[{_esc(marks)} marks]</b>"
                story.append(Paragraph(q_line, _n))
                story.append(Paragraph(f"<b>Jibu:</b> {_esc(it.get('a') or '')}", _qa))
        for tip in data.get('tips', []) or []:
            if tip:
                story.append(Paragraph(f"📌 {_esc(tip)}", _n))
        if data.get('summary'):
            story.append(Paragraph(f"<b>Muhtasari:</b> {_esc(data.get('summary'))}", _n))
    else:
        # Plain text / legacy content
        for line in (ms.content or '').split('\n'):
            line = line.strip()
            if not line:
                story.append(Spacer(1, 4))
            else:
                story.append(Paragraph(_esc(line), _n))

    doc.build(story)
    buffer.seek(0)
    safe_name = f"MarkingScheme_{ms.subject_name or 'Scheme'}_{ms.class_name or ''}".replace(' ', '_')
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}.pdf"'
    return response

