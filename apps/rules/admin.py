from django.contrib import admin

from apps.rules.models import Interpretation, RuleArticle, RuleSource, RuleVersion


@admin.register(RuleSource)
class RuleSourceAdmin(admin.ModelAdmin):
    list_display = ["name", "organisation", "priority"]
    prepopulated_fields = {"slug": ["name"]}


@admin.register(RuleVersion)
class RuleVersionAdmin(admin.ModelAdmin):
    list_display = ["source", "edition", "language", "state", "active"]
    list_filter = ["source", "language", "state", "active"]


@admin.register(RuleArticle)
class RuleArticleAdmin(admin.ModelAdmin):
    list_display = ["number", "title", "section", "version"]
    list_filter = ["version"]
    search_fields = ["number", "title", "text"]
    raw_id_fields = ["parent"]


@admin.register(Interpretation)
class InterpretationAdmin(admin.ModelAdmin):
    list_display = ["title", "version", "origin", "date"]
    raw_id_fields = ["version", "articles", "carried_to", "source_message"]
    list_filter = ["status", "author"]
