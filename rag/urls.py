from django.urls import path
from . import views

urlpatterns = [
    path('chats/', views.chat_list_create_view, name='chat-list-create'),
    path('chats/<uuid:session_id>/', views.chat_detail_view, name='chat-detail'),
    path('citations/<uuid:chunk_id>/', views.citation_detail_view, name='citation-detail'),
]
