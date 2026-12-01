from django import forms
from .models import PersonalInfo, InfoEntry


class PersonalInfoForm(forms.Form):
    key = forms.CharField(max_length=100, label='Taarifa (mf. jina, email)')
    value = forms.CharField(widget=forms.Textarea(attrs={'rows': 2}), required=False, label='Thamani')


class InfoEntryForm(forms.ModelForm):
    class Meta:
        model = InfoEntry
        fields = ['category', 'title', 'content', 'tags']
        widgets = {
            'content': forms.Textarea(attrs={'rows': 4}),
        }


class CreateFormForm(forms.Form):
    title = forms.CharField(max_length=255, label='Kichwa cha Form')
    description = forms.CharField(widget=forms.Textarea(attrs={'rows': 2}), required=False, label='Maelezo')
    # questions as JSON text for simplicity
    questions_json = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 8}),
        required=False,
        label='Maswali (JSON)',
        help_text='Weka maswali kwa format JSON. Mfano: [{"type":"text","title":"Jina lako?","required":true}]',
    )
