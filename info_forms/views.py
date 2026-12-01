import json
import logging
import os

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseBadRequest, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.conf import settings

from .models import PersonalInfo, InfoEntry, CreatedForm, GoogleCredential
from .forms import PersonalInfoForm, InfoEntryForm, CreateFormForm
from . import google_forms
from .docx_import import parse_docx
import json

logger = logging.getLogger(__name__)


@login_required
def dashboard(request):
    infos = PersonalInfo.objects.filter(user=request.user)
    entries = InfoEntry.objects.filter(user=request.user)[:10]
    forms = CreatedForm.objects.filter(user=request.user)[:10]
    return render(request, 'info_forms/dashboard.html', {
        'infos': infos,
        'entries': entries,
        'forms': forms,
        'forms_available': google_forms.forms_available(request.user),
    })


# ---------- Personal info ----------
@login_required
def info_list(request):
    if request.method == 'POST':
        form = PersonalInfoForm(request.POST)
        if form.is_valid():
            key = form.cleaned_data['key'].strip()
            value = form.cleaned_data['value']
            PersonalInfo.objects.update_or_create(
                user=request.user, key=key, defaults={'value': value}
            )
            messages.success(request, 'Taarifa imehifadhiwa.')
            return redirect('info_forms:info_list')
    else:
        form = PersonalInfoForm()
    infos = PersonalInfo.objects.filter(user=request.user)
    return render(request, 'info_forms/info_list.html', {'form': form, 'infos': infos})


@login_required
def info_delete(request, pk):
    obj = get_object_or_404(PersonalInfo, pk=pk, user=request.user)
    obj.delete()
    messages.success(request, 'Imefutwa.')
    return redirect('info_forms:info_list')


# ---------- Entries ----------
@login_required
def entry_list(request):
    entries = InfoEntry.objects.filter(user=request.user)
    return render(request, 'info_forms/entry_list.html', {'entries': entries})


@login_required
def entry_create(request):
    if request.method == 'POST':
        form = InfoEntryForm(request.POST)
        if form.is_valid():
            e = form.save(commit=False)
            e.user = request.user
            e.save()
            messages.success(request, 'Maelezo yamehifadhiwa.')
            return redirect('info_forms:entry_list')
    else:
        form = InfoEntryForm()
    return render(request, 'info_forms/entry_form.html', {'form': form, 'title': 'Ongeza maelezo'})


@login_required
def entry_edit(request, pk):
    obj = get_object_or_404(InfoEntry, pk=pk, user=request.user)
    if request.method == 'POST':
        form = InfoEntryForm(request.POST, instance=obj)
        if form.is_valid():
            form.save()
            messages.success(request, 'Imerekebishwa.')
            return redirect('info_forms:entry_list')
    else:
        form = InfoEntryForm(instance=obj)
    return render(request, 'info_forms/entry_form.html', {'form': form, 'title': 'Rekebisha maelezo'})


@login_required
def entry_delete(request, pk):
    obj = get_object_or_404(InfoEntry, pk=pk, user=request.user)
    obj.delete()
    messages.success(request, 'Imefutwa.')
    return redirect('info_forms:entry_list')


# ---------- Forms ----------
@login_required
def form_list(request):
    forms = CreatedForm.objects.filter(user=request.user)
    return render(request, 'info_forms/form_list.html', {
        'forms': forms,
        'forms_available': google_forms.forms_available(request.user),
    })


@login_required
def form_create(request):
    if request.method == 'POST':
        form = CreateFormForm(request.POST)
        if form.is_valid():
            title = form.cleaned_data['title']
            desc = form.cleaned_data['description']
            qtext = form.cleaned_data['questions_json']
            try:
                questions = google_forms.questions_from_json(qtext)
            except Exception as e:
                messages.error(request, f'JSON ya maswali si sahihi: {e}')
                return render(request, 'info_forms/form_create.html', {'form': form})
            try:
                form_id, responder_url, edit_url = google_forms.create_form(title, desc, user=request.user)
                if questions:
                    google_forms.add_questions(form_id, questions, user=request.user)
                CreatedForm.objects.create(
                    user=request.user, title=title, form_id=form_id,
                    edit_url=edit_url, responder_url=responder_url,
                )
                messages.success(request, 'Form imetengenezwa!')
                return redirect('info_forms:form_list')
            except Exception as e:
                messages.error(request, f'Kosa la Google: {e}')
                return render(request, 'info_forms/form_create.html', {'form': form})
    else:
        form = CreateFormForm()
    return render(request, 'info_forms/form_create.html', {'form': form})


@login_required
def form_import(request):
    """Upload a .docx and auto-generate Google Form questions from it."""
    if request.method == 'POST' and request.FILES.get('docx'):
        f = request.FILES['docx']
        try:
            qs = parse_docx(f)
        except Exception as e:
            messages.error(request, f'Kosa la kusoma faili: {e}')
            return render(request, 'info_forms/form_import.html', {'stage': 'upload'})
        qjson = json.dumps(qs, ensure_ascii=False, indent=2)
        return render(request, 'info_forms/form_import.html', {
            'stage': 'preview',
            'questions_json': qjson,
            'count': len(qs),
            'forms_available': google_forms.forms_available(request.user),
        })
    if request.method == 'POST' and request.POST.get('create') == '1':
        title = request.POST.get('title', '').strip() or 'Form from document'
        desc = request.POST.get('description', '').strip()
        qtext = request.POST.get('questions_json', '')
        try:
            questions = google_forms.questions_from_json(qtext)
        except Exception as e:
            messages.error(request, f'JSON ya maswali si sahihi: {e}')
            return render(request, 'info_forms/form_import.html', {
                'stage': 'preview', 'questions_json': qtext, 'count': 0,
                'forms_available': google_forms.forms_available(request.user),
            })
        try:
            form_id, responder_url, edit_url = google_forms.create_form(title, desc, user=request.user)
            if questions:
                google_forms.add_questions(form_id, questions, user=request.user)
            CreatedForm.objects.create(
                user=request.user, title=title, form_id=form_id,
                edit_url=edit_url, responder_url=responder_url,
            )
            messages.success(request, 'Form imetengenezwa kutoka document!')
            return redirect('info_forms:form_list')
        except Exception as e:
            messages.error(request, f'Kosa la Google: {e}')
            return render(request, 'info_forms/form_import.html', {
                'stage': 'preview', 'questions_json': qtext, 'count': len(questions),
                'forms_available': google_forms.forms_available(request.user),
            })
    return render(request, 'info_forms/form_import.html', {'stage': 'upload'})


@login_required
def form_detail(request, pk):
    cf = get_object_or_404(CreatedForm, pk=pk, user=request.user)
    try:
        info = google_forms.get_form(cf.form_id, user=request.user)
    except Exception as e:
        messages.error(request, f'Kosa: {e}')
        info = None
    return render(request, 'info_forms/form_detail.html', {'cf': cf, 'info': info})


@login_required
def form_responses(request, pk):
    cf = get_object_or_404(CreatedForm, pk=pk, user=request.user)
    try:
        resps = google_forms.list_responses(cf.form_id, user=request.user)
    except Exception as e:
        messages.error(request, f'Kosa: {e}')
        resps = []
    return render(request, 'info_forms/form_responses.html', {'cf': cf, 'responses': resps})


# ---------- Google OAuth connect ----------
@login_required
def google_connect(request):
    cid = google_forms._client_id()
    csec = google_forms._client_secret()
    if not cid or not csec:
        messages.error(request, 'GMAIL_CLIENT_ID/SECRET hazijawekwa.')
        return redirect('info_forms:dashboard')
    from google_auth_oauthlib.flow import Flow
    redirect_uri = request.build_absolute_uri(reverse('info_forms:google_callback'))
    if redirect_uri.startswith('http://') and 'localhost' not in redirect_uri and '127.0.0.1' not in redirect_uri:
        redirect_uri = 'https://' + redirect_uri[len('http://'):]
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": cid,
                "client_secret": csec,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
        scopes=google_forms.SCOPES,
    )
    flow.redirect_uri = redirect_uri
    auth_url, state = flow.authorization_url(
        access_type='offline', include_granted_scopes='true', prompt='consent'
    )
    request.session['google_oauth_state'] = state
    return HttpResponseRedirect(auth_url)


@login_required
def google_callback(request):
    state = request.session.get('google_oauth_state')
    if not state or state != request.GET.get('state'):
        messages.error(request, 'State mismatch.')
        return redirect('info_forms:dashboard')
    cid = google_forms._client_id()
    csec = google_forms._client_secret()
    redirect_uri = request.build_absolute_uri(reverse('info_forms:google_callback'))
    if redirect_uri.startswith('http://') and 'localhost' not in redirect_uri and '127.0.0.1' not in redirect_uri:
        redirect_uri = 'https://' + redirect_uri[len('http://'):]
    from google_auth_oauthlib.flow import Flow
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": cid,
                "client_secret": csec,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
        scopes=google_forms.SCOPES,
        state=state,
    )
    flow.redirect_uri = redirect_uri
    auth_response = request.build_absolute_uri()
    if auth_response.startswith('http://') and 'localhost' not in auth_response and '127.0.0.1' not in auth_response:
        auth_response = 'https://' + auth_response[len('http://'):]
    flow.fetch_token(authorization_response=auth_response)
    creds = flow.credentials
    if not creds.refresh_token:
        messages.error(request, 'Hakuna refresh token. Jaribu tena ukiwa na prompt=consent.')
        return redirect('info_forms:dashboard')
    GoogleCredential.objects.update_or_create(
        user=request.user,
        defaults={'refresh_token': creds.refresh_token, 'scopes': ' '.join(creds.scopes or [])},
    )
    messages.success(request, 'Google account imeunganishwa.')
    return redirect('info_forms:dashboard')
