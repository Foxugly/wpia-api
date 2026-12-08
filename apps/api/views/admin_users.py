"""Superadmin: list, invite and (de)activate accounts."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response

from apps.accounts.models import UI_LANGUAGES
from apps.accounts.services import invite_user, set_active
from apps.api.access import SuperadminView
from apps.api.views.base import Pages


class AccountOutSerializer(serializers.ModelSerializer[Any]):
    #: The invitation was sent but no password was chosen yet.
    invited = serializers.SerializerMethodField()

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
        ]

    def get_invited(self, user: Any) -> bool:
        return not user.email_confirmed


class InviteSerializer(serializers.Serializer[dict[str, Any]]):
    email = serializers.EmailField(max_length=254)
    ui_language = serializers.ChoiceField(choices=UI_LANGUAGES, default="fr")


class AccountPatchSerializer(serializers.Serializer[dict[str, Any]]):
    is_active = serializers.BooleanField()


class AccountListView(SuperadminView):
    pagination_class = Pages

    @extend_schema(
        operation_id="admin_users_list",
        parameters=[
            OpenApiParameter("q", OpenApiTypes.STR, description="Email contains")
        ],
        responses=AccountOutSerializer(many=True),
    )
    def get(self, request: Request) -> Response:
        qs = get_user_model().objects.order_by("email")
        if q := request.query_params.get("q", "").strip():
            qs = qs.filter(email__icontains=q)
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
        user = get_object_or_404(get_user_model(), pk=user_id)
        set_active(user, s.validated_data["is_active"])
        return Response(AccountOutSerializer(user).data)
