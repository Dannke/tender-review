import json
import uuid
from dataclasses import asdict

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from .domain import ACTORS, LONDON, TASKS, InputError, shown
from .imports import application_now, import_update, lock_card, open_public
from .models import Card
from .operations import command, open_demo, plan_effect, preview, submitted
from .source import FIELDS, notice_url, parse_release

EVENT_NAMES = {
    "source": "Получены публикации",
    "decision": "Решение по плану",
    "price": "Подтверждена закупочная цена",
    "questions_sent": "Отмечена отправка вопросов",
    "questions_deadline": "Изменён внутренний срок вопросов",
    "kit_done": "Проверен комплект",
    "submitted": "Отмечена подача заявки",
}
KINDS = {"tender": "Условия подачи", "planning": "Планирование", "outcome": "Итог закупки",
         "unknown": "Другая стадия", "ambiguous": "Требует проверки"}
OUTCOMES = {"awarded": "Опубликовано присуждение", "cancelled": "Закупка отменена",
            "completed": "Процедура завершена"}


def actor_from(value):
    return value if isinstance(value, str) and value in ACTORS else "anna"


def wants_json(request):
    return request.content_type == "application/json" or "application/json" in request.headers.get("Accept", "")


def csrf_failure(request, reason=""):
    message = "Сессия формы устарела. Обновите страницу и повторите действие."
    if wants_json(request):
        return JsonResponse({"error": message}, status=403)
    return render(request, "error.html", {"error": message}, status=403)


def reject_constant(value):
    raise ValueError(value)


def input_data(request):
    if request.content_type == "application/json":
        try:
            values = json.loads(request.body, parse_constant=reject_constant)
        except (ValueError, RecursionError) as error:
            raise InputError("Некорректный JSON запроса.", status=400) from error
        if not isinstance(values, dict):
            raise InputError("Ожидается объект JSON.", status=400)
        return values
    return request.POST.dict()


def card_url(card_id, actor="anna"):
    return reverse("card", args=[card_id]) + (f"?as={actor}" if actor in ("ilya", "olga") else "")


def cards_context():
    return {"cards": Card.objects.select_related("current").order_by("-created_at")}


@require_GET
def home(request):
    return render(request, "home.html", cards_context())


def display_input(value):
    return value.astimezone(LONDON).strftime("%Y-%m-%dT%H:%M") if value else ""


def with_links(references):
    return [{**ref, "url": notice_url(ref["id"])} for ref in references or []]


def history_context(card):
    releases = []
    for row in card.releases.select_related("body__publication").order_by("pk"):
        training = row.body.publication.source == "Учебный сценарий"
        item = parse_release(row.body.body, scenario=training)
        releases.append({"id": item.id, "at": item.time, "kind": KINDS[item.kind], "status": OUTCOMES.get(item.status),
                         "url": notice_url(item.id), "training": training, "digest": row.body.digest[:12],
                         "body_id": row.body_id, "fields": [
                             {"label": label, "state": item.fields[key][0], "value": item.fields[key][1]}
                             for key, (_, label) in FIELDS.items()
                         ] if item.kind == "tender" else []})
    counts = {}
    for item in releases:
        counts[item["id"]] = counts.get(item["id"], 0) + 1
    for item in releases:
        item["variant"] = counts[item["id"]] > 1
    releases.sort(key=lambda item: item["at"], reverse=True)
    events = []
    for item in card.events.select_related("conditions").order_by("-at", "-pk"):
        snapshot = item.conditions.details if item.conditions else {}
        events.append({"item": item, "label": EVENT_NAMES[item.kind],
                       "basis": with_links(snapshot.get("latest")),
                       "fields": [{
                           "label": label, **snapshot["fields"][key],
                           "release": with_links(snapshot["fields"][key]["release"]),
                       } for key, (_, label) in FIELDS.items()] if "fields" in snapshot else []})
    return {"releases": releases, "events": events}


@transaction.atomic
def card_context(card_id, actor, **extra):
    card = lock_card(card_id)
    tasks = {task.kind: task for task in card.tasks.all()}
    current = card.current
    fields = current.details["fields"]
    now = application_now(card)
    deadline = current.official_submission_deadline
    outcome = current.details["outcome"]
    is_submitted = submitted(tasks)
    expired = bool(deadline and now >= deadline and not fields["submission"]["issue"])
    read_only = bool(is_submitted or outcome or expired)
    price = card.prices.order_by("-pk").first()
    plan = card.planned_submission_at
    keep = plan_effect(card, tasks, price, plan, now)
    plan_blocked = read_only or bool(fields["submission"]["issue"]) or deadline is None
    diff_event = card.events.filter(kind="source", payload__changed=True).first()
    changes = diff_event.payload["changes"] if diff_event else {}
    field_rows = [{
        "label": label, "key": key, **fields[key], "release": with_links(fields[key]["release"]),
        "changed": key in changes, "old": changes.get(key, {}).get("before"),
    } for key, (_, label) in FIELDS.items()]
    task_rows = [{"kind": kind, "label": label, "task": tasks[kind],
                  "person": ACTORS[owner][0], "role": ACTORS[owner][1],
                  "deadline": tasks[kind].deadline if kind == "questions" else plan,
                  "command_id": uuid.uuid4(), "deadline_command_id": uuid.uuid4()} for kind, (label, owner) in TASKS.items()]
    reasons = []
    if not is_submitted:
        if not keep.allowed:
            reasons.append(keep.message)
        if keep.allowed and (keep.code != "covered" or tasks["price"].status != "confirmed"):
            reasons.append("Илья должен подтвердить цену на дату плана.")
        if tasks["kit"].status != "done" and not read_only:
            reasons.append("Ольга должна проверить комплект.")
    notification_rows = (tasks["price"].reviews.select_related(
        "notification", "decision__event__conditions", "confirmation").order_by("-pk"))
    notifications = [{
        "review": review, "notification": review.notification,
        "basis": with_links(review.decision.event.conditions.details["latest"]),
        "effect": review.decision.event.payload["effect"],
        "new_plan": review.decision.new_plan,
    } for review in notification_rows]
    return {
        "card": card, "actor": actor, "actors": ACTORS, "task_rows": task_rows, "fields": field_rows,
        "keep_command": uuid.uuid4(), "plan_command": uuid.uuid4(),
        "releases_current": with_links(current.details["latest"]),
        "outcome": OUTCOMES[outcome["status"]] if outcome else "",
        "outcome_release": with_links([outcome])[0] if outcome else None,
        "now": now, "expired": expired, "submitted": is_submitted, "read_only": read_only,
        "price": price, "keep": asdict(keep), "candidate_default": display_input(card.demo_candidate if card.demo_candidate != plan else None),
        "questions_default": display_input(tasks["questions"].deadline),
        "questions_disputed": fields["questions"]["issue"],
        "questions_passed": bool(current.official_questions_deadline and now >= current.official_questions_deadline),
        "plan_blocked": plan_blocked,
        "submission_reasons": reasons, "notifications": notifications,
        "open_notifications": sum(1 for row in notifications if not row["review"].closed_at),
        "initial": bool(diff_event and diff_event.payload["initial"]),
        **history_context(card), **extra,
    }


@require_GET
def show_card(request, card_id):
    actor = actor_from(request.GET.get("as"))
    try:
        return render(request, "card.html", card_context(card_id, actor))
    except InputError as error:
        raise Http404(str(error)) from error


def post_error(request, error, actor="anna", card_id=None, values=None):
    if wants_json(request):
        return JsonResponse({"error": str(error), "field": error.field, "code": error.code}, status=error.status)
    if card_id and error.status != 404:
        context = card_context(card_id, actor, error=str(error), error_code=error.code, draft=values or {})
        return render(request, "card.html", context, status=error.status)
    context = {**cards_context(), "error": str(error), "draft": values or {}}
    return render(request, "home.html", context, status=error.status)


@require_POST
def open_card(request, mode):
    values = {}
    try:
        values = input_data(request)
        actor = values.get("actor", "anna")
        if mode == "demo":
            card = open_demo(actor)
        elif mode == "public":
            card, _ = open_public(values.get("source"), actor)
        else:
            raise InputError("Действие не найдено.", status=404)
        url = card_url(card.id)
        if wants_json(request):
            return JsonResponse({"card_id": str(card.id), "url": url}, status=201)
        return redirect(url)
    except InputError as error:
        return post_error(request, error, values=values)


@require_GET
def history(request, card_id):
    try:
        context = card_context(card_id, actor_from(request.GET.get("as")))
    except InputError as error:
        return JsonResponse({"error": str(error)}, status=error.status)
    return render(request, "history.html", context)


@require_GET
def preview_plan(request, card_id):
    try:
        result = preview(card_id, request.GET.get("actor", "anna"),
                         request.GET.get("candidate"), keep=request.GET.get("kind") == "keep")
        return JsonResponse(result)
    except InputError as error:
        return JsonResponse({"error": str(error), "field": error.field, "code": error.code}, status=error.status)


def import_message(result):
    if result["conflicts"]:
        return "Получено противоречивое содержание. Проверьте предупреждение в карточке."
    if not result["added"]:
        return "Новых редакций нет."
    if not result["changed_fields"]:
        return "История источника обновлена. Текущие сроки сохранены."
    return "Публикации получены. Проверьте изменения сроков."


@require_POST
def action(request, card_id, operation):
    actor = "anna"
    values = {}
    try:
        values = input_data(request)
        actor = values.pop("actor", "anna")
        values.pop("csrfmiddlewaretoken", None)
        if operation == "update":
            result = import_update(card_id, actor)
            result["message"] = import_message(result)
        elif operation in ("decision", "price", "complete", "questions-deadline"):
            result = command(card_id, actor, operation, values)
        else:
            raise InputError("Действие не найдено.", status=404)
        url = card_url(card_id, actor)
        if wants_json(request):
            return JsonResponse({**result, "url": url})
        context = card_context(card_id, actor, success=result["message"])
        return render(request, "card.html", context)
    except InputError as error:
        return post_error(request, error, actor_from(actor), card_id, values)


@require_GET
def release_variant(request, card_id, body_id):
    try:
        link = Card.objects.get(pk=card_id).releases.select_related("body").get(body_id=body_id)
    except ObjectDoesNotExist as error:
        raise Http404 from error
    return JsonResponse(link.body.body, json_dumps_params={"ensure_ascii": False, "indent": 2})


def not_found(request, exception):
    return render(request, "error.html", {"error": "Страница или карточка не найдена."}, status=404)
