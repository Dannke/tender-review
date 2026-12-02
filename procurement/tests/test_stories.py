import uuid
from unittest.mock import patch

from django.test import TestCase

from procurement.domain import source_moment
from procurement.fixtures import espo_release, load_fixture
from procurement.models import Card, Notification, Review
from procurement.operations import apply_training, open_demo
from procurement.source import BASE, PACKAGE, SourceError

OCID = "ocds-h6vhtk-051bce"
NOTICE = "084772-2025"
BEFORE = "2026-01-22T10:00"
AFTER = "2026-01-26T10:00"


def request_params(card, **params):
    card.refresh_from_db()
    return {"conditions_version": card.current_id, "work_version": card.work_version,
            "command_id": str(uuid.uuid4()), **params}


def source_fixture(url):
    key = url.removeprefix(BASE + PACKAGE)
    names = {OCID: "espo", NOTICE: "espo-notice", "ocds-h6vhtk-05f9df": "aberdeen"}
    return load_fixture("public", names[key])


class UserStories(TestCase):
    def begin(self, updated=True):
        response = self.client.post("/open/demo/", {}, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        card = Card.objects.get(pk=response.json()["card_id"])
        self.assertEqual(card.tasks.count(), 4)
        if updated:
            reply = self.post(card, "update")
            self.assertEqual(reply.json()["added"], 1)
        return card

    def post(self, card, operation, **params):
        return self.client.post(f"/cards/{card.pk}/actions/{operation}/", params, content_type="application/json")

    def get_preview(self, card, candidate=AFTER):
        response = self.client.get(f"/cards/{card.pk}/preview/", {"candidate": candidate})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def move(self, card, candidate=AFTER, kind="move"):
        return self.post(card, "decision", **request_params(card, candidate=candidate, kind=kind))

    def price(self, card, amount="101,50", until="2026-01-28"):
        return self.post(card, "price", **request_params(card, actor="ilya", amount=amount,
                                                        valid_through=until, currency="GBP"))

    def counts(self, card, decisions, reviews, notifications):
        self.assertEqual(card.decisions.count(), decisions)
        self.assertEqual(Review.objects.filter(task__card=card).count(), reviews)
        self.assertEqual(Notification.objects.filter(review__task__card=card).count(), notifications)
        self.assertEqual(card.tasks.count(), 4)

    def test_us01_notice_and_ocid_open_one_archived_card(self):
        with patch("procurement.source.read_package", side_effect=source_fixture) as fetch:
            first = self.client.post("/open/public/", {"source": f" {BASE}/Notice/{NOTICE}?utm_source=test "},
                                     content_type="application/json")
            self.assertEqual(first.status_code, 201)
            second = self.client.post("/open/public/", {"source": OCID}, content_type="application/json")
            third = self.client.post("/open/public/", {"source": BASE + PACKAGE + OCID}, content_type="application/json")
            self.assertEqual(first.json(), second.json())
            self.assertEqual(first.json(), third.json())
            self.assertEqual([call.args[0] for call in fetch.call_args_list],
                             [BASE + PACKAGE + NOTICE] + [BASE + PACKAGE + OCID] * 3)
        card = Card.objects.get()
        self.assertIsNone(card.planned_submission_at)
        self.assertFalse(card.prices.exists())
        self.counts(card, 0, 0, 0)
        page = self.client.get(first.json()["url"])
        self.assertContains(page, "Архив")
        self.assertContains(page, "Опубликовано присуждение")
        self.assertContains(page, "План не задан")
        self.assertContains(page, "Цена не подтверждена")
        self.assertContains(page, "26.01.2026, 12:00")
        self.assertNotContains(page, "Подана · отметка команды")

    def test_us02_keep_only_records_anna_once(self):
        card = self.begin()
        self.assertEqual(self.move(card, kind="keep").status_code, 200)
        self.assertEqual(self.move(card, kind="keep").status_code, 200)
        self.counts(card, 1, 0, 0)
        self.assertEqual(card.events.get(kind="decision").actor, "anna")
        self.assertEqual(card.tasks.get(kind="questions").status, "done")
        self.assertEqual(card.tasks.get(kind="price").status, "confirmed")
        card.refresh_from_db()
        self.assertEqual(card.planned_submission_at, source_moment(BEFORE + "Z"))
        page = self.client.get(f"/cards/{card.pk}/")
        self.assertContains(page, "19.01.2026, 17:00")
        self.assertContains(page, "15.01.2026, 17:00")
        self.assertContains(page, "22.01.2026, 12:00")

    def test_us03_preview_warns_owner_then_covers_23_without_writes(self):
        card = self.begin()
        first = self.get_preview(card)
        self.assertEqual(first["effect"]["code"], "review")
        self.assertEqual(first["effect"]["owner"], "ilya")
        self.assertEqual(first["price"]["valid_through"], "2026-01-23")
        self.assertEqual({row["task"]: row["owner"] for row in first["impacts"]},
                         {"price": "ilya", "kit": "olga", "submission": "anna"})
        self.assertEqual(self.get_preview(card, "2026-01-23T10:00")["effect"]["code"], "covered")
        self.assertContains(self.client.get(f"/cards/{card.pk}/"), "22.01.2026, 10:00")
        card.refresh_from_db()
        self.assertEqual(card.planned_submission_at, source_moment(BEFORE + "Z"))
        self.counts(card, 0, 0, 0)

    def test_us04_ilya_answers_the_single_review_and_history_remains_linked(self):
        card = self.begin()
        self.assertEqual(self.move(card).status_code, 200)
        self.counts(card, 1, 1, 1)
        task = card.tasks.get(kind="price")
        self.assertEqual(task.status, "review")
        review = task.reviews.get()
        self.assertEqual(review.notification.recipient, "ilya")
        self.assertIsNone(review.closed_at)
        self.assertContains(self.client.get(f"/cards/{card.pk}/?as=ilya"), 'href="#task-price"')
        self.assertEqual(self.price(card).status_code, 200)
        review.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(task.status, "confirmed")
        self.assertEqual(review.close_reason, "price")
        self.assertEqual(str(review.confirmation.amount), "101.50")
        self.assertIsNotNone(review.closed_at)
        history = self.client.get(f"/cards/{card.pk}/history/")
        for item in ("100,00", "101,50", "23.01.2026", "28.01.2026", "Анна", "Илья", "Notice/086076-2025"):
            self.assertContains(history, item)
        self.counts(card, 1, 1, 1)

    def test_us05_lost_response_replay_and_repeat_import(self):
        card = self.begin()
        params = request_params(card, candidate=AFTER, kind="move")
        accepted = self.post(card, "decision", **params)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(self.post(card, "decision", **params).json(), accepted.json())
        self.assertEqual(self.post(card, "decision", **{**params, "candidate": BEFORE}).status_code, 409)
        self.assertEqual(self.post(card, "update").json()["added"], 0)
        self.assertEqual(card.releases.filter(body__publication__release_id="086076-2025").count(), 1)
        self.counts(card, 1, 1, 1)

    def test_us06_new_conditions_make_preview_stale(self):
        card = self.begin()
        self.assertEqual(self.get_preview(card)["effect"]["code"], "review")
        old = request_params(card, candidate=AFTER, kind="move")
        apply_training(card.pk, "third")
        reply = self.post(card, "decision", **old)
        self.assertEqual((reply.status_code, reply.json()["code"]), (409, "stale"))
        card.refresh_from_db()
        self.assertEqual(card.planned_submission_at, source_moment(BEFORE + "Z"))
        self.counts(card, 0, 0, 0)
        self.assertEqual(self.get_preview(card)["effect"]["code"], "outside")
        self.assertEqual(self.move(card, "2026-01-25T10:00").status_code, 200)
        self.counts(card, 1, 1, 1)

    def test_us07_price_between_preview_and_commit_removes_the_review_after_recalculation(self):
        card = self.begin()
        self.assertEqual(self.get_preview(card)["effect"]["code"], "review")
        old = request_params(card, candidate=AFTER, kind="move")
        self.assertEqual(self.price(card, "100,00").status_code, 200)
        self.assertEqual(self.post(card, "decision", **old).json()["code"], "stale")
        self.assertEqual(self.get_preview(card)["effect"]["code"], "covered")
        self.assertEqual(self.move(card).status_code, 200)
        self.counts(card, 1, 0, 0)

    def test_us08_questions_limit_and_internal_deadline_are_independent(self):
        card = open_demo("anna", questions_sent=False)
        self.post(card, "update")
        task = card.tasks.get(kind="questions")
        self.assertEqual(task.deadline, source_moment("2026-01-15T12:00Z"))
        self.assertEqual(self.post(card, "questions-deadline", **request_params(
            card, questions_deadline="2026-01-18T12:00", reason="new_deadline")).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.deadline, source_moment("2026-01-18T12:00Z"))
        entry = card.events.get(kind="questions_deadline")
        self.assertEqual((entry.actor, entry.payload["reason"]), ("anna", "Новый срок вопросов"))
        sent = self.begin(updated=False)
        before = sent.tasks.get(kind="questions").completed_at
        self.post(sent, "update")
        after = sent.tasks.get(kind="questions")
        self.assertEqual((after.status, after.completed_at), ("done", before))
        self.counts(card, 0, 0, 0)

    def test_us09_shortened_deadline_keeps_conflicting_plan_until_replaced(self):
        card = self.begin()
        apply_training(card.pk, "shorter")
        page = self.client.get(f"/cards/{card.pk}/")
        self.assertContains(page, "Плановая подача должна быть раньше официального срока")
        self.assertEqual(self.move(card, kind="keep").status_code, 422)
        self.assertEqual(self.move(card, "2026-01-21T10:00").status_code, 200)
        self.assertEqual(card.tasks.get(kind="price").status, "confirmed")
        self.counts(card, 1, 0, 0)

    def test_us10_return_to_covered_plan_closes_existing_review(self):
        card = self.begin()
        self.assertEqual(self.move(card).status_code, 200)
        self.assertEqual(self.move(card, BEFORE).status_code, 200)
        review = Review.objects.get(task__card=card)
        self.assertEqual(review.close_reason, "plan")
        self.assertEqual(card.tasks.get(kind="price").status, "confirmed")
        self.assertEqual(card.prices.count(), 1)
        self.counts(card, 2, 1, 1)

    def test_us11_complete_kit_then_submit_after_price(self):
        card = self.begin()
        self.assertEqual(self.move(card).status_code, 200)
        self.assertEqual(self.post(card, "complete", **request_params(card, task="kit")).status_code, 403)
        self.assertEqual(self.post(card, "complete", **request_params(card, task="kit", actor="olga")).status_code, 200)
        failure = self.post(card, "complete", **request_params(card, task="submission"))
        self.assertIn("подтвердить цену", failure.json()["error"])
        self.assertEqual(failure.status_code, 409)
        self.assertEqual(self.price(card).status_code, 200)
        mark = request_params(card, task="submission")
        first = self.post(card, "complete", **mark)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.post(card, "complete", **mark).json(), first.json())
        self.assertEqual(card.events.filter(kind="submitted").count(), 1)
        self.assertEqual(self.move(card, BEFORE).status_code, 409)
        state = card.tasks.get(kind="submission")
        self.assertEqual(state.completed_by, "anna")
        self.assertIsNotNone(state.completed_at)
        self.assertContains(self.client.get(f"/cards/{card.pk}/"), "Подана · отметка команды")
        self.assertContains(self.client.get(f"/cards/{card.pk}/history/"), "Отмечена подача заявки")

    def test_us12_offline_demo_and_working_card_retains_last_check(self):
        with patch("procurement.source.read_package", side_effect=source_fixture):
            opened = self.client.post("/open/public/", {"source": OCID}, content_type="application/json")
        public = Card.objects.get(pk=opened.json()["card_id"])
        saved = (public.current_id, public.checked_at)
        with patch("procurement.source.read_package", side_effect=SourceError(
                "Связь с Find a Tender недоступна.", status=503, code="source_network")) as fetch:
            card = self.begin()
            self.assertEqual(self.move(card).status_code, 200)
            self.assertEqual(self.price(card).status_code, 200)
            fetch.assert_not_called()
            self.assertEqual(self.post(public, "update").status_code, 503)
        public.refresh_from_db()
        self.assertEqual((public.current_id, public.checked_at), saved)
        self.assertContains(self.client.get(opened.json()["url"]), "26.01.2026, 12:00")
        with patch("procurement.source.read_package", side_effect=source_fixture):
            reply = self.post(public, "update")
            self.assertEqual(reply.status_code, 200)
            self.assertIn("Новых редакций нет", reply.json()["message"])
