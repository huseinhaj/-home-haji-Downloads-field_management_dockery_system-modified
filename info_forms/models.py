from django.db import models
from django.contrib.auth import get_user_model

User = get_user_model()


class PersonalInfo(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='personal_infos')
    key = models.CharField(max_length=100)
    value = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'key')
        ordering = ['key']

    def __str__(self):
        return f"{self.user} - {self.key}"


class InfoEntry(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='info_entries')
    category = models.CharField(max_length=100, default='general')
    title = models.CharField(max_length=255)
    content = models.TextField(blank=True)
    tags = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class CreatedForm(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_forms')
    title = models.CharField(max_length=255)
    form_id = models.CharField(max_length=255)
    edit_url = models.URLField(blank=True)
    responder_url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class GoogleCredential(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='google_credentials')
    refresh_token = models.TextField()
    scopes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user',)

    def __str__(self):
        return f"Google creds for {self.user}"
