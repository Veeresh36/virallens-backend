from django.urls import path
from . import views

urlpatterns = [
    path('', views.document_list_create_view, name='document-list-create'),
    path('<uuid:doc_id>/', views.document_detail_view, name='document-detail'),
    path('<uuid:doc_id>/versions/', views.document_versions_view, name='document-versions'),
    path('<uuid:doc_id>/versions/<uuid:version_id>/activate/', views.activate_version_view, name='document-version-activate'),
]
