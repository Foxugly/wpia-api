import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

User = get_user_model()


@pytest.mark.django_db
def test_create_user_by_email():
    user = User.objects.create_user("Alice@Example.be", password="x" * 12)
    assert user.email == "alice@example.be"
    assert user.email_confirmed is False
    assert user.ui_language == "fr"
    assert not hasattr(user, "username") or user.username is None
    assert user.check_password("x" * 12)


@pytest.mark.django_db
def test_email_is_unique_case_insensitive():
    User.objects.create_user("a@x.be")
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.create_user("A@X.be")


@pytest.mark.django_db
def test_create_superuser_confirmed():
    admin = User.objects.create_superuser("root@x.be", "x" * 12)
    assert admin.is_superuser and admin.is_staff and admin.email_confirmed


@pytest.mark.django_db
def test_create_user_requires_email():
    with pytest.raises(ValueError):
        User.objects.create_user("")


def test_ui_language_choices():
    field = User._meta.get_field("ui_language")
    assert [c for c, _ in field.choices] == ["fr", "nl", "en", "it", "es"]
