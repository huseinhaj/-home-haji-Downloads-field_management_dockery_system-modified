from django.contrib import admin
from .models import PersonalInfo, InfoEntry, CreatedForm, GoogleCredential

admin.site.register(PersonalInfo)
admin.site.register(InfoEntry)
admin.site.register(CreatedForm)
admin.site.register(GoogleCredential)
