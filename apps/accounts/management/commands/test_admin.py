"""The superadmin account used to check the production screens (`on`, `off`,
`status`).

`on` creates or re-activates it with the password read on stdin
(`--password-stdin`), so the password never reaches the process list or a
shell history; the owner keeps it in SSM outside `/wpia/prod/`. `off`
deactivates it and drops its password: its tokens stop working at once
(simplejwt refuses inactive users). It never touches another account."""

from __future__ import annotations

import sys
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

#: A reserved domain (RFC 2606): no mail can ever reach it.
EMAIL = "visual-check@wpia.invalid"


class Command(BaseCommand):
    help = "Turn the visual-check superadmin account on or off."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("action", choices=["on", "off", "status"])
        parser.add_argument(
            "--password-stdin",
            action="store_true",
            help="Read the new password on stdin (required with `on`).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        users = get_user_model().objects
        user = users.filter(email=EMAIL).first()
        action = options["action"]
        if action == "status":
            state = "absent" if user is None else ("on" if user.is_active else "off")
            self.stdout.write(f"{EMAIL}: {state}")
            return
        if action == "off":
            if user is not None:
                user.is_active = False
                user.set_unusable_password()
                user.save(update_fields=["is_active", "password"])
            self.stdout.write(f"{EMAIL}: off")
            return
        if not options["password_stdin"]:
            raise CommandError("`on` needs --password-stdin.")
        password = sys.stdin.read().strip()
        try:
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        if user is None:
            user = users.create_superuser(EMAIL, password)
        else:
            user.set_password(password)
            user.is_active = user.is_superuser = user.is_staff = True
            user.email_confirmed = True
            user.save()
        self.stdout.write(f"{EMAIL}: on")
