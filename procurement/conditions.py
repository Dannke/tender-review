from itertools import groupby

from .domain import encoded, source_moment


def publication_reference(release):
    return {"id": release.id, "at": encoded(release.time), "kind": release.kind}


def materialize(records):
    """Fold stored variants by publication time. Missing fields carry their earlier provenance."""
    by_id = {}
    for record in records:
        by_id.setdefault(record.id, []).append(record)

    timeline = []
    for variants in by_id.values():
        first = variants[0]
        timeline.append((first.time, first, False))
        if len(variants) > 1:
            applicable = [item for item in variants if item.kind in ("tender", "ambiguous")]
            if applicable:
                conflict_at = max(item.time for item in variants)
                timeline.append((conflict_at, applicable[0], True))
    timeline.sort(key=lambda row: (row[0], row[1].id))

    fields = {key: {"value": None, "release": None, "issue": None} for key in ("submission", "questions")}
    latest = []
    title = number = ""
    outcome = None
    for _, changes in groupby(timeline, key=lambda row: row[0]):
        group = list(changes)
        conditions = [release for _, release, conflict in group
                      if not conflict and release.kind in ("tender", "ambiguous")]
        outcomes = [release for _, release, conflict in group if not conflict and release.status
                    and release.kind != "ambiguous"]
        if outcomes:
            chosen = next((release for release in outcomes if release.status == "cancelled"), outcomes[0])
            outcome = {**publication_reference(chosen), "status": chosen.status}
        if conditions:
            latest = [publication_reference(release) for release in conditions]
            titles = {release.title for release in conditions if release.title}
            numbers = {release.number for release in conditions if release.number}
            if len(titles) == 1:
                title = titles.pop()
            if len(numbers) == 1:
                number = numbers.pop()
        conflicts = [release.id for _, release, conflict in group if conflict]
        for field in fields:
            entries = [(release, *release.fields[field]) for release in conditions if release.kind == "tender"]
            explicit = [(release, state, value) for release, state, value in entries if state != "missing"]
            values = {value for _, state, value in explicit if state == "value"}
            invalid = [value for _, state, value in explicit if state == "invalid"]
            mixed = [release.id for release in conditions if release.kind == "ambiguous"]
            issue = None
            if len(values) > 1 or values and invalid:
                issue = "Публикации с одинаковым временем сообщают разные условия"
            elif invalid:
                issue = invalid[0]
            elif values:
                fields[field] = {
                    "value": values.pop(),
                    "release": [publication_reference(release) for release, _, _ in explicit],
                    "issue": None,
                }
            if mixed:
                issue = "Несовместимые стадии в публикации " + ", ".join(mixed)
            if conflicts:
                issue = "Разное содержание под одним ID: " + ", ".join(conflicts)
            if issue:
                fields[field]["issue"] = issue

    submission, questions = fields["submission"], fields["questions"]
    if (not questions["issue"] and submission["value"] and questions["value"]
            and source_moment(questions["value"]) > source_moment(submission["value"])):
        questions["issue"] = "Срок вопросов позже крайнего срока подачи"

    return {"fields": fields, "latest": latest, "title": title, "number": number, "outcome": outcome}
