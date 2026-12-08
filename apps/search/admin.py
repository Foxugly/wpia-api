from django.contrib import admin

from apps.search.models import GlossaryTerm


@admin.register(GlossaryTerm)
class GlossaryTermAdmin(admin.ModelAdmin):
    list_display = ["term_fr", "terms_en", "active"]
    search_fields = ["term_fr"]
