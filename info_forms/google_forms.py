"""Google Forms API helpers for the info_forms app."""
import json
import os
import logging

from django.conf import settings
from django.contrib.auth import get_user_model

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/forms.body",
    "https://www.googleapis.com/auth/forms.responses.readonly",
    "https://www.googleapis.com/auth/drive.file",
]


def _build_credentials(user=None):
    """Return google.oauth2.credentials.Credentials, or None if unavailable."""
    # 1. Per-user stored token
    if user is not None and getattr(user, 'is_authenticated', False):
        try:
            from .models import GoogleCredential
            gc = GoogleCredential.objects.filter(user=user).first()
            if gc and gc.refresh_token:
                from google.oauth2.credentials import Credentials
                return Credentials(
                    token=None,
                    refresh_token=gc.refresh_token,
                    client_id=_client_id(),
                    client_secret=_client_secret(),
                    token_uri='https://oauth2.googleapis.com/token',
                    scopes=SCOPES,
                )
        except Exception as e:
            logger.warning(f"Per-user creds lookup failed: {e}")

    # 2. Global env fallback
    rt = getattr(settings, 'GOOGLE_FORMS_REFRESH_TOKEN', '') or getattr(settings, 'GMAIL_REFRESH_TOKEN', '')
    cid = _client_id()
    csec = _client_secret()
    if rt and cid and csec:
        from google.oauth2.credentials import Credentials
        return Credentials(
            token=None,
            refresh_token=rt,
            client_id=cid,
            client_secret=csec,
            token_uri='https://oauth2.googleapis.com/token',
            scopes=SCOPES,
        )
    return None


def _client_id():
    return getattr(settings, 'GMAIL_CLIENT_ID', '') or os.environ.get('GMAIL_CLIENT_ID', '')


def _client_secret():
    return getattr(settings, 'GMAIL_CLIENT_SECRET', '') or os.environ.get('GMAIL_CLIENT_SECRET', '')


def get_service(user=None):
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = _build_credentials(user)
    if creds is None:
        raise RuntimeError(
            "Google credentials not configured. Set GOOGLE_FORMS_REFRESH_TOKEN (or connect your Google account)."
        )
    if not creds.valid:
        creds.refresh(Request())
    return build("forms", "v1", credentials=creds, cache_discovery=False)


def forms_available(user=None):
    return _build_credentials(user) is not None


# ---------- Question builders ----------
def make_question(title, qtype, **kwargs):
    if qtype in ("pageBreak", "section"):
        return {"title": title, "pageBreakItem": {}}
    if qtype in ("textBlock", "description"):
        return {"title": title, "description": kwargs.get("description", ""), "textItem": {}}
    if qtype == "text":
        q = {"textQuestion": {"paragraph": False}}
    elif qtype == "paragraph":
        q = {"textQuestion": {"paragraph": True}}
    elif qtype in ("choice", "checkbox", "dropdown"):
        ctype = {"choice": "RADIO", "checkbox": "CHECKBOX", "dropdown": "DROP_DOWN"}[qtype]
        q = {"choiceQuestion": {"type": ctype, "options": [{"value": o} for o in kwargs.get("options", [])]}}
    elif qtype == "scale":
        q = {"scaleQuestion": {
            "low": kwargs.get("low", 1),
            "high": kwargs.get("high", 5),
            "lowLabel": kwargs.get("low_label", ""),
            "highLabel": kwargs.get("high_label", ""),
        }}
    elif qtype == "date":
        q = {"dateQuestion": {"includeTime": kwargs.get("include_time", False)}}
    elif qtype == "time":
        q = {"timeQuestion": {"duration": kwargs.get("duration", False)}}
    else:
        raise ValueError(f"Unknown question type: {qtype}")

    item = {"title": title, "questionItem": {"question": q}}
    if kwargs.get("required"):
        item["questionItem"]["question"]["required"] = True
    return item


def create_form(title, description="", user=None):
    service = get_service(user)
    form = service.forms().create(body={"info": {"title": title}}).execute()
    form_id = form["formId"]
    responder_url = form.get("responderUri")
    edit_url = f"https://docs.google.com/forms/d/{form_id}/edit"

    if description:
        service.forms().batchUpdate(
            formId=form_id,
            body={"requests": [{"updateFormInfo": {
                "info": {"description": description},
                "updateMask": "description",
            }}]},
        ).execute()

    return form_id, responder_url, edit_url


def add_questions(form_id, questions, user=None):
    service = get_service(user)
    try:
        form = service.forms().get(formId=form_id).execute()
        start = len(form.get("items", []) or [])
    except Exception:
        start = 0
    # Chunk to stay within Forms API batch limits.
    chunk_size = 40
    for offset in range(0, len(questions), chunk_size):
        chunk = questions[offset:offset + chunk_size]
        requests = []
        for i, q in enumerate(chunk):
            requests.append({"createItem": {"item": q, "location": {"index": start + offset + i}}})
        if not requests:
            continue
        try:
            service.forms().batchUpdate(formId=form_id, body={"requests": requests}).execute()
        except Exception:
            # Fall back to one-by-one so a single bad item doesn't drop the rest.
            for i, q in enumerate(chunk):
                try:
                    service.forms().batchUpdate(
                        formId=form_id,
                        body={"requests": [{"createItem": {"item": q, "location": {"index": start + offset + i}}}]},
                    ).execute()
                except Exception as e:
                    logger.warning(f"Skipped question due to error: {e}")


def get_form(form_id, user=None):
    service = get_service(user)
    return service.forms().get(formId=form_id).execute()


def list_responses(form_id, user=None):
    service = get_service(user)
    resp = service.forms().responses().list(formId=form_id).execute()
    return resp.get("responses", [])


def questions_from_json(text):
    """Parse a JSON list of question specs into Forms API item dicts."""
    if not text or not text.strip():
        return []
    data = json.loads(text)
    out = []
    for spec in data:
        qtype = spec.get("type", "text")
        title = spec.get("title", "").strip()
        if not title:
            continue
        kwargs = {k: v for k, v in spec.items() if k not in ("type", "title")}
        out.append(make_question(title, qtype, **kwargs))
    return out
