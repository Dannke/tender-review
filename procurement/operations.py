import uuid
from dataclasses import asdict

from django.db import transaction

from .domain import (
    InputError, calendar_day, encoded, evaluate, local_moment, london_date,
    money, shown, source_moment,
)
from .fixtures import demo_settings, espo_release, load_fixture
from .imports import application_now, card_tasks, event, lock_card, require_role, store_releases
from .models import Card, Command, Decision, Notification, PriceConfirmation, Review
from .source import canonical_digest


def price_snapshot(price):
    if price is None:
        return None
    return {"id": price.pk, "amount": str(price.amount), "currency": price.currency,
            "valid_through": price.price_valid_through.isoformat(), "actor": price.actor,
            "at": encoded(price.at)}


@transaction.atomic
def open_demo(actor, *, questions_sent=True):
    require_role(actor, "anna")
    scenario = demo_settings()
    card = Card.objects.create(
        ocid=scenario["ocid"], mode="demo", demo_now=source_moment(scenario["now"]),
        demo_candidate=source_moment(scenario["candidate"]), planned_submission_at=source_moment(scenario["plan"]),
        work_version=1,
    )
    card_tasks(card)
    store_releases(card, [espo_release(scenario["initial_release"])], actor, automatic=True)
    questions = card.tasks.get(kind="questions")
    questions.deadline = source_moment(scenario["questions_deadline"])
    if questions_sent:
        questions.status = "done"
        questions.completed_by = "anna"
        questions.completed_at = source_moment(scenario["questions_sent_at"])
        event(card, "questions_sent", "anna", {"training": True}, at=questions.completed_at)
    questions.save()
    initial = scenario["price"]
    price = PriceConfirmation.objects.create(
        card=card, amount=money(initial["amount"], initial["currency"]),
        price_valid_through=calendar_day(initial["valid_through"]), actor="ilya", at=source_moment(initial["at"]),
    )
    card.tasks.filter(kind="price").update(status="confirmed", completed_by="ilya", completed_at=price.at)
    event(card, "price", "ilya", {"price": price_snapshot(price), "training": True}, at=price.at)
    return card


@transaction.atomic
def apply_training(card_id, name):
    card = lock_card(card_id)
    if card.mode != "demo":
        raise InputError("Учебные события доступны только в демо.")
    release = load_fixture("scenarios", "releases").get(name)
    if release is None:
        raise InputError("Учебное событие не найдено.")
    return store_releases(card, [release], "anna")


def submitted(tasks):
    return tasks["submission"].status == "done"


def plan_effect(card, tasks, price, candidate, now):
    current = card.current
    return evaluate(
        candidate, current.official_submission_deadline, price.price_valid_through if price else None, now,
        disputed=bool(current.details["fields"]["submission"]["issue"]),
        closed=submitted(tasks) or bool(current.details["outcome"]),
    )


def plan_impacts(old_plan, candidate, tasks, effect):
    if not effect.allowed:
        return []
    impacts = {}
    if candidate != old_plan:
        for kind in ("price", "kit", "submission"):
            impacts[kind] = {"task": kind, "owner": tasks[kind].owner, "deadline": encoded(candidate)}
    if effect.task:
        price = impacts.setdefault(effect.task, {"task": effect.task, "owner": effect.owner})
        price["action"] = effect.code
    elif tasks["price"].status == "review":
        price = impacts.setdefault("price", {"task": "price", "owner": tasks["price"].owner})
        price["action"] = "close_review"
    return list(impacts.values())


@transaction.atomic
def preview(card_id, actor, value=None, *, keep=False):
    require_role(actor, "anna")
    card = lock_card(card_id)
    tasks = {task.kind: task for task in card.tasks.all()}
    candidate = card.planned_submission_at if keep else local_moment(value)
    price = card.prices.order_by("-pk").first()
    effect = plan_effect(card, tasks, price, candidate, application_now(card))
    return {
        "conditions_version": card.current_id, "work_version": card.work_version,
        "current": shown(card.planned_submission_at), "candidate": shown(candidate),
        "price": price_snapshot(price), "effect": asdict(effect),
        "impacts": plan_impacts(card.planned_submission_at, candidate, tasks, effect),
    }


def require_workable(card, tasks, now):
    if submitted(tasks) or card.current.details["outcome"]:
        raise InputError("Карточка доступна для просмотра.", status=409)
    deadline = card.current.official_submission_deadline
    if deadline and not card.current.details["fields"]["submission"]["issue"] and now >= deadline:
        raise InputError("Официальный срок подачи истёк.", status=409)


def close_review(review, now, reason, price=None):
    if review:
        review.closed_at = now
        review.close_reason = reason
        review.confirmation = price
        review.save(update_fields=["closed_at", "close_reason", "confirmation"])


def mark_price_task(task, price, status):
    task.status = status
    task.completed_at = price.at if status == "confirmed" else None
    task.completed_by = price.actor if status == "confirmed" else ""
    task.save(update_fields=["status", "completed_at", "completed_by"])


def reconcile_price(task, price, decision, effect, now):
    review = task.reviews.filter(closed_at__isnull=True).first()
    if effect.code == "review":
        mark_price_task(task, price, "review")
        if review:
            review.decision = decision
            review.save(update_fields=["decision"])
        else:
            review = Review.objects.create(task=task, decision=decision, opened_at=now)
            Notification.objects.create(review=review, recipient=task.owner, at=now)
        return review.pk
    if review:
        close_review(review, now, "plan", price)
        mark_price_task(task, price, "confirmed")
        return review.pk
    return None


def decide(card, tasks, price, actor, params, now):
    keep = params.get("kind") == "keep"
    if params.get("kind") not in ("keep", "move"):
        raise InputError("Выберите решение по плану.", field="candidate")
    old_plan = card.planned_submission_at
    candidate = old_plan if keep else local_moment(params.get("candidate"))
    effect = plan_effect(card, tasks, price, candidate, now)
    if not effect.allowed:
        raise InputError(effect.message, field="candidate", code=effect.code)
    if not keep and candidate == old_plan:
        raise InputError("Дата совпадает с текущей. Выберите «Оставить план».", field="candidate")
    basis = {
        "conditions_version": card.current_id, "work_version": card.work_version,
        "old": encoded(old_plan), "new": encoded(candidate),
        "price": price_snapshot(price), "impacts": plan_impacts(old_plan, candidate, tasks, effect),
        "reason": "Просмотрено изменение заказчика" if keep else "Изменение плана команды",
        "effect": asdict(effect),
    }
    digest = canonical_digest({key: basis[key] for key in ("conditions_version", "old", "new", "price")})
    if keep:
        previous = card.decisions.filter(kind="keep", basis_digest=digest).first()
        if previous:
            return {"decision_id": previous.pk, "message": "Решение оставить план уже сохранено."}, False

    card.planned_submission_at = candidate
    card.save(update_fields=["planned_submission_at"])
    journal = event(card, "decision", actor, basis, at=now)
    decision = Decision.objects.create(
        event=journal, card=card, price=price, old_plan=old_plan, new_plan=candidate,
        kind=params["kind"], basis_digest=digest,
    )
    review_id = reconcile_price(tasks["price"], price, decision, effect, now)
    if review_id is not None:
        journal.payload["review_id"] = review_id
        journal.save(update_fields=["payload"])
    return {"decision_id": decision.pk, "message": "План оставлен." if keep else "Дата подачи согласована."}, True


def confirm_price(card, tasks, price, actor, params, now):
    amount = money(params.get("amount"), params.get("currency"))
    until = calendar_day(params.get("valid_through"))
    plan = card.planned_submission_at
    if plan and until < london_date(plan):
        raise InputError(f"Цена должна действовать до {london_date(plan):%d.%m.%Y} включительно или дольше.",
                         field="valid_through")
    new_price = PriceConfirmation.objects.create(card=card, amount=amount, price_valid_through=until, actor=actor, at=now)
    task = tasks["price"]
    review = task.reviews.filter(closed_at__isnull=True).first()
    close_review(review, now, "price", new_price)
    mark_price_task(task, new_price, "confirmed")
    event(card, "price", actor, {
        "previous": price_snapshot(price), "price": price_snapshot(new_price), "plan": encoded(plan),
        "review_id": review.pk if review else None,
    }, at=now)
    message = "Цена подтверждена." if plan else "Цена записана. Действие цены будет проверено после выбора даты."
    return {"price_id": new_price.pk, "message": message}, True


QUESTION_REASONS = {"new_deadline": "Новый срок вопросов", "specialist": "Решение специалиста"}


def questions_guard(card):
    if card.current.details["fields"]["questions"]["issue"]:
        raise InputError("Срок вопросов требует проверки.", status=409)
    return card.current.official_questions_deadline


def move_questions(card, tasks, price, actor, params, now):
    task = tasks["questions"]
    if task.status == "done":
        raise InputError("Вопросы уже отправлены.", status=409)
    external = questions_guard(card)
    if external is None:
        raise InputError("Источник не указал внешний срок вопросов.", field="questions_deadline")
    candidate = local_moment(params.get("questions_deadline"), "questions_deadline")
    if not now < candidate < external:
        raise InputError("Внутренний срок должен быть позже текущего времени и раньше внешнего срока вопросов.",
                         field="questions_deadline")
    reason = QUESTION_REASONS.get(params.get("reason")) if isinstance(params.get("reason"), str) else None
    if reason is None:
        raise InputError("Укажите основание изменения.", field="reason")
    old = task.deadline
    if old == candidate:
        return {"message": "Внутренний срок уже установлен."}, False
    task.deadline = candidate
    task.save(update_fields=["deadline"])
    event(card, "questions_deadline", actor,
          {"old": encoded(old), "new": encoded(candidate), "reason": reason}, at=now)
    return {"message": "Внутренний срок вопросов сохранён."}, True


def complete_task(card, tasks, price, actor, params, now):
    kind = params["task"]
    task = tasks[kind]
    if task.status == "done":
        return {"message": "Отметка уже сохранена."}, False
    if kind == "questions":
        external = questions_guard(card)
        if external and now >= external:
            raise InputError("Внешний срок вопросов уже истёк.", status=409)
    if kind == "submission":
        effect = plan_effect(card, tasks, price, card.planned_submission_at, now)
        if not effect.allowed:
            raise InputError(effect.message, status=409, code=effect.code)
        if effect.code != "covered" or tasks["price"].status != "confirmed":
            raise InputError("Для отметки подачи Илья должен подтвердить цену на дату плана.", status=409)
        if tasks["kit"].status != "done":
            raise InputError("Для отметки подачи Ольга должна проверить комплект.", status=409)
    task.status = "done"
    task.completed_by = actor
    task.completed_at = now
    task.save(update_fields=["status", "completed_by", "completed_at"])
    kind_to_event = {"questions": "questions_sent", "kit": "kit_done", "submission": "submitted"}
    payload = {"plan": encoded(card.planned_submission_at), "assessment": "Источник не указал срок" if kind == "questions" and external is None else ""}
    event(card, kind_to_event[kind], actor, payload, at=now)
    return {"message": {"questions": "Вопросы отмечены отправленными.", "kit": "Комплект отмечен готовым.",
                        "submission": "Подача зафиксирована."}[kind]}, True


OPERATIONS = {
    "decision": ("anna", decide),
    "price": ("ilya", confirm_price),
    "questions-deadline": ("anna", move_questions),
    "complete": (None, complete_task),
}


def version_value(params, key):
    value = params.get(key)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value)
    raise InputError("Передайте версии карточки.", status=400)


@transaction.atomic
def command(card_id, actor, operation, params):
    expected, apply = OPERATIONS[operation]
    if operation == "complete":
        kind = params.get("task")
        if kind not in ("questions", "kit", "submission"):
            raise InputError("Выберите задачу.")
        expected = "olga" if kind == "kit" else "anna"
    require_role(actor, expected)
    try:
        key = uuid.UUID(str(params.get("command_id")))
    except (ValueError, AttributeError) as error:
        raise InputError("Передайте идентификатор команды.", status=400) from error
    external = version_value(params, "conditions_version")
    work = version_value(params, "work_version")
    digest = canonical_digest([operation, actor, params])
    card = lock_card(card_id)
    previous = Command.objects.filter(card=card, key=key).first()
    if previous:
        if previous.digest != digest:
            raise InputError("Этот идентификатор уже использован для другой команды.", status=409)
        return previous.result
    tasks = {task.kind: task for task in card.tasks.all()}
    if external != card.current_id or work != card.work_version:
        # A double click on an accepted keep may have generated a second command ID.
        if (operation == "decision" and params.get("kind") == "keep" and external == card.current_id):
            price = card.prices.order_by("-pk").first()
            old = encoded(card.planned_submission_at)
            basis = canonical_digest({"conditions_version": external, "old": old, "new": old, "price": price_snapshot(price)})
            existing = card.decisions.filter(kind="keep", basis_digest=basis).first()
            if (existing is not None and existing.event.payload.get("work_version") == work
                    and work + 1 == card.work_version and not submitted(tasks)):
                result = {"decision_id": existing.pk, "message": "Решение оставить план уже сохранено."}
                Command.objects.create(card=card, key=key, digest=digest, result=result)
                return result
        raise InputError("Карточка изменилась в другой вкладке. Обновите расчёт и проверьте условия.", status=409, code="stale")
    now = application_now(card)
    require_workable(card, tasks, now)
    price = card.prices.order_by("-pk").first()
    result, changed = apply(card, tasks, price, actor, params, now)
    if changed:
        card.work_version += 1
        card.save(update_fields=["work_version"])
    Command.objects.create(card=card, key=key, digest=digest, result=result)
    return result
