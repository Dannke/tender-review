from django.db import transaction
from django.utils import timezone

from .conditions import materialize
from .domain import TASKS, InputError, source_moment
from .fixtures import demo_settings, espo_release
from .models import Card, CardRelease, Conditions, Event, Publication, ReleaseBody, Task
from .source import SourceError, canonical_digest, fetch_process, parse_release


def application_now(card):
    return card.demo_now or timezone.now()


def event(card, kind, actor="", payload=None, *, at=None):
    return Event.objects.create(card=card, kind=kind, actor=actor, at=at or application_now(card),
                                conditions=card.current, payload=payload or {})


def card_tasks(card):
    Task.objects.bulk_create(Task(card=card, kind=kind, owner=owner) for kind, (_, owner) in TASKS.items())


def lock_card(card_id):
    try:
        return Card.objects.select_for_update().get(pk=card_id)
    except Card.DoesNotExist as error:
        raise InputError("Карточка не найдена.", status=404) from error


def store_releases(card, data, actor="anna", *, automatic=False):
    """The caller holds the card row lock or has just created the row in this transaction."""
    parsed = []
    for raw in data:
        if raw.get("ocid") != card.ocid:
            continue
        release_id = raw.get("id")
        training = card.mode == "demo" and isinstance(release_id, str) and release_id.startswith("training-")
        parsed.append(parse_release(raw, scenario=training))
    created_releases = []
    variants = []
    for release in sorted(parsed, key=lambda item: (item.id, canonical_digest(item.data))):
        source = "Учебный сценарий" if release.id.startswith("training-") else "Find a Tender"
        publication, _ = Publication.objects.get_or_create(source=source, ocid=card.ocid, release_id=release.id)
        body, _ = ReleaseBody.objects.get_or_create(publication=publication, digest=canonical_digest(release.data),
                                                   defaults={"body": release.data})
        _, added = CardRelease.objects.get_or_create(card=card, body=body)
        if added:
            if card.releases.filter(body__publication=publication).exclude(body=body).exists():
                variants.append(release.id)
            else:
                created_releases.append(release.id)

    old = card.current
    if old is None or created_releases or variants:
        applications = card.releases.select_related("body__publication").order_by("pk")
        facts = [parse_release(link.body.body, scenario=link.body.publication.source == "Учебный сценарий")
                 for link in applications]
        details = materialize(facts)
        if not details["latest"]:
            raise SourceError("В истории нет поддерживаемой редакции условий подачи.", 422, "unsupported")
        if old is None or old.details != details:
            fields = details["fields"]
            card.current = Conditions.objects.create(
                card=card, details=details,
                official_submission_deadline=to_moment(fields["submission"]["value"]),
                official_questions_deadline=to_moment(fields["questions"]["value"]),
            )

    if not automatic:
        checked = application_now(card)
        card.checked_at = max(checked, card.checked_at) if card.checked_at else checked
    card.save(update_fields=["current", "checked_at"])
    changed = card.current_id != (old.pk if old else None)
    diff = {}
    if created_releases or variants:
        before = old.details["fields"] if old else {}
        after = card.current.details["fields"]
        diff = {key: {"before": before[key]["value"], "after": after[key]["value"]}
                for key in before if before[key]["value"] != after[key]["value"]}
        event(card, "source", actor, {"new": created_releases, "conflicts": variants, "changes": diff,
                                      "initial": old is None, "changed": changed})
    return {"added": len(created_releases), "conflicts": len(variants), "changed": changed, "changed_fields": list(diff)}


def to_moment(value):
    return source_moment(value) if value else None


def require_role(actor, expected):
    if actor != expected:
        raise InputError("Действие доступно участнику, ответственному за эту операцию.", status=403)


def open_public(value, actor):
    require_role(actor, "anna")
    ocid, package = fetch_process(value)
    with transaction.atomic():
        card, created = Card.objects.get_or_create(ocid=ocid, mode="public")
        card = lock_card(card.pk)
        if created:
            card_tasks(card)
        result = store_releases(card, package, actor)
    return card, result


def import_update(card_id, actor):
    require_role(actor, "anna")
    try:
        card = Card.objects.get(pk=card_id)
    except Card.DoesNotExist as error:
        raise InputError("Карточка не найдена.", status=404) from error
    if card.mode == "demo":
        data = [espo_release(demo_settings()["update_release"])]
    else:
        _, data = fetch_process(card.ocid)
    with transaction.atomic():
        return store_releases(lock_card(card_id), data, actor)
