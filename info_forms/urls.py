from django.urls import path

from . import views

app_name = 'info_forms'

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('info/', views.info_list, name='info_list'),
    path('info/<int:pk>/delete/', views.info_delete, name='info_delete'),
    path('entries/', views.entry_list, name='entry_list'),
    path('entries/new/', views.entry_create, name='entry_create'),
    path('entries/<int:pk>/edit/', views.entry_edit, name='entry_edit'),
    path('entries/<int:pk>/delete/', views.entry_delete, name='entry_delete'),
    path('forms/', views.form_list, name='form_list'),
    path('forms/new/', views.form_create, name='form_create'),
    path('forms/import/', views.form_import, name='form_import'),
    path('forms/<int:pk>/', views.form_detail, name='form_detail'),
    path('forms/<int:pk>/responses/', views.form_responses, name='form_responses'),
    path('google/connect/', views.google_connect, name='google_connect'),
    path('google/callback/', views.google_callback, name='google_callback'),
]
