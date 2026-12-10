"""The stored labels « XYZB 2031, XYZB 1 » become « XYZB 1 (2031) »
(apps.chat.passages.label): only the label, nothing is embedded again."""

from django.db import migrations


def new_label(label: str, names: list[str]) -> str | None:
    """« {name} {edition}, {name} {rest}[ ({title})] » → « {name} {rest} ({edition})… »."""
    for name in names:
        head = f"{name} "
        if not label.startswith(head):
            continue
        cut = label.find(f", {head}", len(head))
        edition = label[len(head) : cut]
        if cut < 0 or not edition or ", " in edition:
            continue
        tail = label[cut + 2 :]
        paren = tail.find(" (")
        number, rest = (tail, "") if paren < 0 else (tail[:paren], tail[paren:])
        return f"{number} ({edition}){rest}"[:400]
    return None


def relabel(apps, schema_editor) -> None:
    RuleSource = apps.get_model("rules", "RuleSource")
    MessageCitation = apps.get_model("chat", "MessageCitation")
    # The longest first: « Blue League » before « Blue ».
    names = sorted(RuleSource.objects.values_list("name", flat=True), key=len)[::-1]
    changed = []
    for citation in MessageCitation.objects.filter(label__contains=", ").iterator():
        label = new_label(citation.label, names)
        if label and label != citation.label:
            citation.label = label
            changed.append(citation)
    MessageCitation.objects.bulk_update(changed, ["label"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0005_message_unread_citations"),
        ("rules", "0008_interpretation_translations"),
    ]

    operations = [migrations.RunPython(relabel, migrations.RunPython.noop)]
