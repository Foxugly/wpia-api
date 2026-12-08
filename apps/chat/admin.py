from django.contrib import admin

from apps.chat.models import Feedback


@admin.register(Feedback)
class FeedbackAdmin(admin.ModelAdmin):
    list_display = ["message", "comment", "handled", "created_at"]
    list_filter = ["handled"]
    raw_id_fields = ["message"]
