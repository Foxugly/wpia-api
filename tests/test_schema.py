from __future__ import annotations

from pathlib import Path

import pytest
from django.core.management import call_command

COMMITTED = Path(__file__).resolve().parent.parent / "openapi-schema.yaml"


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n")


@pytest.mark.django_db
def test_committed_schema_is_current(tmp_path: Path) -> None:
    out = tmp_path / "schema.yaml"
    call_command("spectacular", "--file", str(out), "--validate", "--fail-on-warn")
    assert COMMITTED.is_file(), "run: manage.py spectacular --file openapi-schema.yaml"
    assert _norm(COMMITTED.read_text(encoding="utf-8")) == _norm(
        out.read_text(encoding="utf-8")
    ), (
        "openapi-schema.yaml is stale: regenerate it with "
        "`python manage.py spectacular --file openapi-schema.yaml --validate`"
    )
