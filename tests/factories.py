"""Small builders shared by the tests."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model

PWD = "a-long-enough-password"


def make_user(email: str, **kw: Any) -> Any:
    kw.setdefault("email_confirmed", True)
    return get_user_model().objects.create_user(email, PWD, **kw)


def make_admin(email: str = "admin@x.be") -> Any:
    return get_user_model().objects.create_superuser(email, PWD)


def client_for(user: Any, *, mfa: bool = True) -> Any:
    """An API client with a real JWT; `mfa` sets the second-factor claim."""
    from rest_framework.test import APIClient
    from rest_framework_simplejwt.tokens import AccessToken

    token = AccessToken.for_user(user)
    token["mfa"] = mfa
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def make_note(*articles: Any, **fields: Any) -> Any:
    """An interpretation about these articles (not indexed for the search)."""
    from apps.rules.models import Interpretation

    note = Interpretation.objects.create(version_id=articles[0].version_id, **fields)
    note.articles.set(articles)
    return note
