"""Who may administer: the superadmin, signed in with the second factor."""

from __future__ import annotations

from typing import Any

from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.request import Request
from rest_framework.views import APIView

from apps.api_auth.policy import token_has_mfa


class MfaRequired(APIException):
    status_code = 403
    default_code = "mfa_required"
    default_detail = "Sign in again with your second factor."


class SuperadminView(APIView):
    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if not request.user.is_superuser:
            raise PermissionDenied("Superadmin only.")
        if not token_has_mfa(request):
            raise MfaRequired()
