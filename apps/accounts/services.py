"""Account writes: registration, invitation, (de)activation, deletion."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.db import transaction

from apps.accounts import emails
from apps.api.errors import ServiceError


def _protected() -> ServiceError:
    # Removing the superadmin could leave nobody to administer the site.
    return ServiceError(
        "superadmin_protected", "A superadmin account cannot be removed."
    )


def invite_user(email: str, ui_language: str = "fr") -> Any:
    """Create the account (no usable password) and mail the link that sets one.

    Inviting a pending account again sends a new mail."""
    users = get_user_model().objects
    with transaction.atomic():
        user, created = users.get_or_create(
            email=email.strip().lower(), defaults={"ui_language": ui_language}
        )
        if not created and (user.email_confirmed or not user.is_active):
            raise ServiceError("account_exists", "This address already has an account.")
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
    # After the commit: the link must never point to a rolled-back account.
    emails.send_invitation(user)
    return user


def register(email: str, ui_language: str = "fr") -> None:
    """Anyone may ask for an account: the mailed link (same as an invitation) sets
    the password, so only the owner of the mailbox ever chooses one.

    The caller answers the same in every case (no account enumeration):
    - new address: the account is created, pending, and the link is mailed;
    - pending (registered or invited, never confirmed): the link is mailed again;
    - confirmed: a mail says the account exists and how to reset the password;
    - deactivated by the superadmin: nothing is sent."""
    users = get_user_model().objects
    with transaction.atomic():
        user, created = users.get_or_create(
            email=email.strip().lower(), defaults={"ui_language": ui_language}
        )
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
    if not user.is_active:
        return
    if user.email_confirmed:
        emails.send_account_exists(user)
    else:
        emails.send_signup(user)


def set_active(user: Any, active: bool) -> None:
    from apps.api_auth.sessions import revoke_refresh_tokens

    if user.is_superuser and not active:
        raise _protected()
    user.is_active = active
    user.save(update_fields=["is_active"])
    if not active:
        revoke_refresh_tokens(user.pk)


def delete_by_admin(user: Any, by: Any) -> None:
    """The superadmin removes an account: its conversations go with it."""
    if user.pk == by.pk:
        raise ServiceError("cannot_delete_self", "You cannot delete your own account.")
    if user.is_superuser:
        raise _protected()
    user.delete()


def delete_account(user: Any, password: str) -> None:
    """The person leaves (GDPR): the account and its conversations are deleted."""
    if user.is_superuser:
        raise _protected()
    if not user.check_password(password):
        raise ServiceError("invalid_password", "The password is not correct.")
    user.delete()
