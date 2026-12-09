"""Superadmin: accounts (list, invite, edit, delete) and the plans."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers, status
from rest_framework.request import Request
from rest_framework.response import Response

from apps.accounts.models import UI_LANGUAGES, Plan
from apps.accounts.services import delete_by_admin, invite_user, set_active
from apps.api.access import SuperadminView
from apps.api.errors import ServiceError
from apps.api.views.base import Pages
from apps.chat import quota


class AccountOutSerializer(serializers.ModelSerializer[Any]):
    #: The invitation was sent but no password was chosen yet.
    invited = serializers.SerializerMethodField()
    #: The plan in force today (the default one when `plan` is empty or ended).
    plan_in_force = serializers.SerializerMethodField()
    questions_today = serializers.SerializerMethodField()

    class Meta:
        model = get_user_model()
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "invited",
            "is_active",
            "is_superuser",
            "last_login",
            "date_joined",
            "plan",
            "plan_until",
            "plan_in_force",
            "questions_today",
        ]

    def get_invited(self, user: Any) -> bool:
        return not user.email_confirmed

    def get_plan_in_force(self, user: Any) -> str | None:
        plan = None if user.is_superuser else quota.plan_of(user)
        return plan.name if plan else None

    def get_questions_today(self, user: Any) -> int:
        return quota.used(user)


class InviteSerializer(serializers.Serializer[dict[str, Any]]):
    email = serializers.EmailField(max_length=254)
    ui_language = serializers.ChoiceField(choices=UI_LANGUAGES, default="fr")


class AccountPatchSerializer(serializers.Serializer[dict[str, Any]]):
    first_name = serializers.CharField(max_length=150, allow_blank=True, required=False)
    last_name = serializers.CharField(max_length=150, allow_blank=True, required=False)
    is_active = serializers.BooleanField(required=False)
    #: Empty = the default plan.
    plan = serializers.PrimaryKeyRelatedField(
        queryset=Plan.objects.all(), allow_null=True, required=False
    )
    #: Last day of `plan`, inclusive; empty = no end.
    plan_until = serializers.DateField(allow_null=True, required=False)


#: The `status` filter of the account list.
STATUSES = {
    "active": Q(is_active=True, email_confirmed=True),
    "blocked": Q(is_active=False),
    "invited": Q(is_active=True, email_confirmed=False),
}


class AccountListView(SuperadminView):
    pagination_class = Pages

    @extend_schema(
        operation_id="admin_users_list",
        parameters=[
            OpenApiParameter(
                "q", OpenApiTypes.STR, description="Email or name contains"
            ),
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                enum=list(STATUSES),
                description="active: can sign in; blocked: deactivated; "
                "invited: no password chosen yet",
            ),
            OpenApiParameter(
                "plan",
                OpenApiTypes.STR,
                description="A plan id, or `none` for the accounts without one",
            ),
        ],
        responses=AccountOutSerializer(many=True),
    )
    def get(self, request: Request) -> Response:
        qs = get_user_model().objects.order_by("email")
        params = request.query_params
        if q := params.get("q", "").strip():
            qs = qs.filter(
                Q(email__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
            )
        if wanted := params.get("status"):
            if wanted not in STATUSES:
                raise ServiceError("invalid_filter", "Unknown status.")
            qs = qs.filter(STATUSES[wanted])
        if plan := params.get("plan"):
            if plan == "none":
                qs = qs.filter(plan__isnull=True)
            elif plan.isdigit():
                qs = qs.filter(plan_id=int(plan))
            else:
                raise ServiceError("invalid_filter", "Unknown plan.")
        pager = Pages()
        page = pager.paginate_queryset(qs, request, view=self)
        return pager.get_paginated_response(AccountOutSerializer(page, many=True).data)

    @extend_schema(
        operation_id="admin_users_invite",
        request=InviteSerializer,
        responses={201: AccountOutSerializer},
    )
    def post(self, request: Request) -> Response:
        s = InviteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = invite_user(**s.validated_data)
        return Response(AccountOutSerializer(user).data, status=status.HTTP_201_CREATED)


class AccountDetailView(SuperadminView):
    @extend_schema(
        operation_id="admin_users_update",
        request=AccountPatchSerializer,
        responses=AccountOutSerializer,
    )
    def patch(self, request: Request, user_id: int) -> Response:
        s = AccountPatchSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        user = get_object_or_404(get_user_model(), pk=user_id)
        names = [f for f in ("first_name", "last_name") if f in data]
        for field in names:
            setattr(user, field, data[field].strip())
        if names:
            user.save(update_fields=names)
        if "plan" in data or "plan_until" in data:
            user.plan = data.get("plan", user.plan)
            user.plan_until = data.get("plan_until", user.plan_until)
            user.save(update_fields=["plan", "plan_until"])
        if "is_active" in data:
            set_active(user, data["is_active"])
        return Response(AccountOutSerializer(user).data)

    @extend_schema(
        operation_id="admin_users_delete",
        description="Delete an account and its conversations. Its AI costs stay, "
        "anonymous. Never yourself nor a superadmin.",
        responses={204: None},
    )
    def delete(self, request: Request, user_id: int) -> Response:
        user = get_object_or_404(get_user_model(), pk=user_id)
        delete_by_admin(user, by=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PlanSerializer(serializers.ModelSerializer[Plan]):
    #: Accounts that chose this plan (the default one also serves the others).
    users = serializers.IntegerField(source="accounts", read_only=True, default=0)

    class Meta:
        model = Plan
        fields = ["id", "name", "daily_questions", "is_default", "position", "users"]
        # The single default is kept by `save`, not refused as a duplicate.
        validators: list[Any] = []
        extra_kwargs = {"is_default": {"validators": []}}

    def validate_is_default(self, value: bool) -> bool:
        if not value and self.instance is not None and self.instance.is_default:
            # Another plan becomes the default instead: never none.
            raise ServiceError(
                "default_plan_required", "Make another plan the default instead."
            )
        return value

    def create(self, validated_data: dict[str, Any]) -> Plan:
        if "position" not in validated_data:
            last = Plan.objects.order_by("-position").first()
            validated_data["position"] = last.position + 1 if last else 0
        return super().create(validated_data)

    def save(self, **kwargs: Any) -> Plan:
        with transaction.atomic():
            if self.validated_data.get("is_default"):
                Plan.objects.filter(is_default=True).update(is_default=False)
            return super().save(**kwargs)


class PlanListView(SuperadminView, generics.ListCreateAPIView[Plan]):
    serializer_class = PlanSerializer
    pagination_class = None

    def get_queryset(self) -> Any:
        return Plan.objects.annotate(accounts=Count("users")).order_by("position", "pk")


class PlanDetailView(SuperadminView, generics.RetrieveUpdateDestroyAPIView[Plan]):
    http_method_names = ["get", "patch", "delete", "options"]
    serializer_class = PlanSerializer

    def get_queryset(self) -> Any:
        return Plan.objects.annotate(accounts=Count("users")).order_by("position", "pk")

    def perform_destroy(self, plan: Plan) -> None:
        if plan.is_default:
            raise ServiceError("default_plan_required", "The default plan stays.")
        if plan.users.exists():
            raise ServiceError("plan_in_use", "Accounts still have this plan.")
        plan.delete()
