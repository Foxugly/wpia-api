from django.urls import path

from apps.api.views import (
    admin_articles,
    admin_questions,
    admin_replay,
    admin_rules,
    admin_usage,
    admin_users,
    chat,
    rules,
)

urlpatterns = [
    path("ask/", chat.AskView.as_view()),
    path("conversations/", chat.ConversationListView.as_view()),
    path("conversations/<int:pk>/", chat.ConversationDetailView.as_view()),
    path("feedback/", chat.FeedbackView.as_view()),
    path("usage/", chat.UsageView.as_view()),
    path("rules/", rules.RuleListView.as_view()),
    path("rules/search/", rules.RuleSearchView.as_view()),
    path("rules/<int:pk>/", rules.RuleDetailView.as_view()),
    path("articles/<int:pk>/", rules.ArticleView.as_view()),
    path("admin/users/", admin_users.AccountListView.as_view()),
    path("admin/users/<int:user_id>/", admin_users.AccountDetailView.as_view()),
    path("admin/plans/", admin_users.PlanListView.as_view()),
    path("admin/plans/<int:pk>/", admin_users.PlanDetailView.as_view()),
    path("admin/usage/", admin_usage.UsageStatsView.as_view()),
    path("admin/usage/questions/", admin_usage.QuestionCostListView.as_view()),
    path("admin/articles/<int:pk>/", admin_articles.ArticleIncludedView.as_view()),
    path("admin/replay/", admin_replay.ReplayView.as_view()),
    path("admin/eval-cases/", admin_replay.EvalCaseListView.as_view()),
    path("admin/eval-cases/<int:pk>/", admin_replay.EvalCaseDetailView.as_view()),
    path("admin/sources/", admin_rules.SourceListView.as_view()),
    path("admin/sources/<int:pk>/", admin_rules.SourceDetailView.as_view()),
    path("admin/versions/", admin_rules.VersionListView.as_view()),
    path("admin/versions/preview/", admin_rules.VersionPreviewView.as_view()),
    path("admin/versions/<int:pk>/", admin_rules.VersionDetailView.as_view()),
    path("admin/versions/<int:pk>/embed/", admin_rules.VersionEmbedView.as_view()),
    path("admin/interpretations/", admin_rules.InterpretationListView.as_view()),
    path(
        "admin/interpretations/summary/",
        admin_rules.InterpretationSummaryView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/carry/",
        admin_rules.InterpretationCarryView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/carry/draft/",
        admin_rules.InterpretationCarryDraftView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/history/",
        admin_rules.InterpretationHistoryView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/translate/",
        admin_rules.InterpretationTranslateView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/archive/",
        admin_rules.InterpretationArchiveView.as_view(),
    ),
    path(
        "admin/interpretations/draft/",
        admin_rules.InterpretationDraftView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/replays/",
        admin_replay.InterpretationReplaysView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/validate/",
        admin_rules.InterpretationValidateView.as_view(),
    ),
    path(
        "admin/interpretations/<int:pk>/",
        admin_rules.InterpretationDetailView.as_view(),
    ),
    path("admin/glossary/", admin_rules.GlossaryListView.as_view()),
    path("admin/glossary/<int:pk>/", admin_rules.GlossaryDetailView.as_view()),
    path("admin/feedback/", admin_rules.FeedbackListView.as_view()),
    path("admin/feedback/<int:pk>/", admin_rules.FeedbackDetailView.as_view()),
    path("admin/questions/", admin_questions.QuestionGapListView.as_view()),
    path(
        "admin/questions/<int:pk>/",
        admin_questions.QuestionGapDetailView.as_view(),
    ),
]
