import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from procurement.domain import InputError, source_moment
from procurement.fixtures import espo_release, load_fixture
from procurement.imports import import_update, lock_card, open_public, store_releases
from procurement.models import Card, Notification, Review
from procurement.operations import apply_training, command, open_demo, preview

from .test_stories import AFTER, BEFORE, request_params, source_fixture


def reviews(card):
    return Review.objects.filter(task__card=card)


def publish(card, *releases):
    with transaction.atomic():
        return store_releases(lock_card(card.pk), releases)


def move(card, value, **extra):
    return command(card.pk, "anna", "decision", request_params(card, kind="move", candidate=value, **extra))


class RulesInDatabase(TestCase):
    def test_independently_labelled_training_cases(self):
        for case in load_fixture("scenarios", "expectations"):
            with self.subTest(case=case["id"]):
                card = open_demo("anna")
                import_update(card.pk, "anna")
                if case.get("release"):
                    apply_training(card.pk, case["release"])
                if case["current"] is None:
                    with patch("procurement.source.read_package", side_effect=source_fixture), patch(
                            "procurement.imports.timezone.now", return_value=card.demo_now):
                        card, _ = open_public("ocds-h6vhtk-05f9df", "anna")
                elif case["valid_through"] != "2026-01-23":
                    command(card.pk, "ilya", "price", request_params(
                        card, amount="100.00", currency="GBP", valid_through=case["valid_through"]))
                with patch("procurement.imports.timezone.now", return_value=source_moment("2025-12-24T11:00Z")):
                    effect = preview(card.pk, "anna", case["candidate"])["effect"]
                    self.assertEqual(
                        (effect["code"], effect["task"], effect["owner"], effect["allowed"]),
                        (case["effect"], case["task"], "ilya" if case["task"] else None, case["effect"] != "outside"),
                    )
                    if case["effect"] == "outside":
                        with self.assertRaises(InputError):
                            move(card, case["candidate"])
                    elif case["candidate"] == case["current"]:
                        command(card.pk, "anna", "decision", request_params(card, kind="keep"))
                    else:
                        move(card, case["candidate"])
                self.assertEqual(reviews(card).count(), case["review"])
                self.assertEqual(Notification.objects.filter(review__task__card=card).count(), case["notification"])

    def test_confirmations_are_validated_without_history_mutation(self):
        card = open_demo("anna")
        import_update(card.pk, "anna")
        move(card, AFTER)
        events = card.events.count()
        for amount, currency, until, field in (
            ("100", "GBP", "", "valid_through"), ("100", "GBP", "2026-01-25", "valid_through"),
            ("0", "GBP", "2026-01-28", "amount"), ("-1", "GBP", "2026-01-28", "amount"),
            ("100.001", "GBP", "2026-01-28", "amount"), ("100", "USD", "2026-01-28", "currency"),
        ):
            with self.subTest(amount=amount, currency=currency, until=until), self.assertRaises(InputError) as error:
                command(card.pk, "ilya", "price", request_params(card, amount=amount, currency=currency, valid_through=until))
            self.assertEqual(error.exception.field, field)
        self.assertEqual(card.prices.count(), 1)
        self.assertEqual(card.events.count(), events)
        self.assertIsNone(reviews(card).get().closed_at)

    def test_first_confirmation_before_plan_is_rechecked_when_anna_picks_a_date(self):
        with patch("procurement.source.read_package", side_effect=source_fixture), patch(
                "procurement.imports.timezone.now", return_value=source_moment("2025-12-24T11:00Z")):
            card, _ = open_public("ocds-h6vhtk-05f9df", "anna")
            reply = command(card.pk, "ilya", "price", request_params(
                card, amount="100", currency="GBP", valid_through="2026-01-15"))
            self.assertIn("после выбора даты", reply["message"])
            move(card, "2026-01-16T10:00")
        self.assertEqual(reviews(card).get().notification.recipient, "ilya")

    def test_review_updates_basis_and_new_conflict_after_close_opens_new_request(self):
        card = open_demo("anna")
        import_update(card.pk, "anna")
        move(card, AFTER)
        older = reviews(card).get()
        move(card, "2026-01-25T10:00")
        older.refresh_from_db()
        self.assertEqual(reviews(card).count(), 1)
        self.assertEqual(older.decision.new_plan, source_moment("2026-01-25T10:00Z"))
        move(card, BEFORE)
        move(card, AFTER)
        older.refresh_from_db()
        self.assertEqual(older.close_reason, "plan")
        self.assertEqual(reviews(card).count(), 2)
        self.assertEqual(reviews(card).filter(closed_at__isnull=True).count(), 1)
        self.assertEqual(Notification.objects.filter(review__task__card=card).count(), 2)

    def test_two_demos_are_isolated_and_reproduce_same_outputs(self):
        one, two = open_demo("anna"), open_demo("anna")
        for card in (one, two):
            self.assertEqual(import_update(card.pk, "anna")["added"], 1)
        self.assertEqual(preview(one.pk, "anna", AFTER)["effect"], preview(two.pk, "anna", AFTER)["effect"])
        move(one, AFTER)
        self.assertFalse(reviews(two).exists())
        move(two, "2026-01-23T10:00")
        self.assertEqual(reviews(one).count(), 1)
        self.assertFalse(reviews(two).exists())
        self.assertEqual(one.tasks.count(), 4)
        self.assertEqual(two.tasks.count(), 4)

    def test_expired_clock_blocks_writes_but_extension_reopens_work(self):
        card = open_demo("anna")
        Card.objects.filter(pk=card.pk).update(demo_now=source_moment("2026-01-22T12:00Z"))
        self.assertEqual(preview(card.pk, "anna", "2026-01-23T11:59")["effect"]["code"], "expired")
        with self.assertRaises(InputError):
            move(card, "2026-01-23T11:59")
        import_update(card.pk, "anna")
        first = request_params(card, kind="move", candidate="2026-01-23T11:59")
        self.assertTrue(preview(card.pk, "anna", first["candidate"])["effect"]["allowed"])
        Card.objects.filter(pk=card.pk).update(demo_now=source_moment("2026-01-23T12:00Z"))
        with self.assertRaises(InputError) as error:
            command(card.pk, "anna", "decision", first)
        self.assertEqual(error.exception.code, "past")
        move(card, AFTER)

    def test_questions_without_deadline_can_be_marked(self):
        with patch("procurement.source.read_package", side_effect=source_fixture), patch(
                "procurement.imports.timezone.now", return_value=source_moment("2025-12-24T11:00Z")):
            card, _ = open_public("ocds-h6vhtk-05f9df", "anna")
            self.assertEqual(preview(card.pk, "anna", "2026-01-16T10:00")["effect"]["code"], "initial")
            command(card.pk, "anna", "complete", request_params(card, task="questions"))
        self.assertEqual(card.events.get(kind="questions_sent").payload["assessment"], "Источник не указал срок")


    def test_questions_can_remain_open_during_submission_and_later_imports(self):
        card = open_demo("anna", questions_sent=False)
        command(card.pk, "olga", "complete", request_params(card, task="kit"))
        command(card.pk, "anna", "complete", request_params(card, task="submission"))
        sent = card.tasks.get(kind="submission").completed_at
        import_update(card.pk, "anna")
        card.refresh_from_db()
        self.assertEqual(card.tasks.get(kind="questions").status, "open")
        self.assertEqual(card.tasks.get(kind="submission").completed_at, sent)
        self.assertEqual(card.planned_submission_at, source_moment(BEFORE + "Z"))
        self.assertEqual(card.current.official_submission_deadline, source_moment("2026-01-26T12:00Z"))
        self.assertEqual(card.events.get(kind="submitted").conditions.details["latest"][0]["id"], "084772-2025")

    def test_uncertain_questions_block_only_actions_that_depend_on_their_deadline(self):
        card = open_demo("anna", questions_sent=False)
        update = espo_release("086076-2025")
        update["tender"]["enquiryPeriod"] = {"endDate": None}
        publish(card, update)
        self.assertEqual(preview(card.pk, "anna", AFTER)["effect"]["code"], "review")
        with self.assertRaisesMessage(InputError, "Срок вопросов требует проверки"):
            command(card.pk, "anna", "complete", request_params(card, task="questions"))
        self.assertEqual(card.tasks.get(kind="questions").status, "open")
        move(card, AFTER)


class ReleaseIntegrity(TestCase):
    def test_late_partial_history_updates_provenance_without_reverting_newer_value(self):
        card = open_demo("anna")
        newer = espo_release("086076-2025")
        newer["tender"].pop("enquiryPeriod")
        publish(card, newer)
        move(card, AFTER)
        recorded = card.events.get(kind="decision")
        middle = copy.deepcopy(newer)
        middle["id"] = "085999-2025"
        middle["date"] = "2025-12-23T11:00:00Z"
        middle["tender"]["tenderPeriod"]["endDate"] = "2026-01-24T12:00:00Z"
        middle["tender"]["enquiryPeriod"] = {"endDate": "2026-01-17T17:00:00Z"}
        publish(card, middle)
        card.refresh_from_db()
        self.assertNotEqual(card.current_id, recorded.conditions_id)
        self.assertEqual(card.current.official_submission_deadline, source_moment("2026-01-26T12:00Z"))
        self.assertEqual(card.current.details["fields"]["questions"]["release"][0]["id"], middle["id"])
        self.assertEqual(recorded.conditions.official_questions_deadline, source_moment("2026-01-15T17:00Z"))
        self.assertEqual(reviews(card).count(), 1)

    def test_same_id_variants_stay_available_and_block_until_resolved(self):
        card = open_demo("anna")
        import_update(card.pk, "anna")
        move(card, AFTER)
        decision = card.events.get(kind="decision")
        edited = espo_release("086076-2025")
        edited["tender"]["tenderPeriod"]["endDate"] = "2026-01-25T12:00:00Z"
        self.assertEqual(publish(card, edited)["conflicts"], 1)
        self.assertEqual(publish(card, edited)["conflicts"], 0)
        card.refresh_from_db()
        self.assertEqual(card.current.official_submission_deadline, source_moment("2026-01-26T12:00Z"))
        self.assertEqual(preview(card.pk, "anna", BEFORE)["effect"]["code"], "uncertain")
        self.assertEqual(card.releases.filter(body__publication__release_id="086076-2025").count(), 2)
        self.assertIn("086076-2025", decision.conditions.details["latest"][0]["id"])
        apply_training(card.pk, "third")
        self.assertEqual(preview(card.pk, "anna", BEFORE)["effect"]["code"], "covered")
        self.assertEqual(reviews(card).count(), 1)

    def test_unknown_release_does_not_change_effective_version(self):
        card = open_demo("anna")
        previous = card.current_id
        release = espo_release("086076-2025")
        release["tag"] = ["futureStage"]
        self.assertFalse(publish(card, release)["changed"])
        card.refresh_from_db()
        self.assertEqual(card.current_id, previous)
        self.assertFalse(reviews(card).exists())


class Transactions(TransactionTestCase):
    @staticmethod
    def race(action_one, action_two):
        barrier = Barrier(2, timeout=10)
        def run(action):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                barrier.wait()
                try:
                    return pid, action()
                except InputError as error:
                    return pid, error
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.submit(run, action_one), pool.submit(run, action_two)
            return [one.result(timeout=15), two.result(timeout=15)]

    def test_two_real_connections_can_only_confirm_one_move(self):
        self.assertEqual(connection.vendor, "postgresql")
        card = open_demo("anna")
        import_update(card.pk, "anna")
        a = request_params(card, kind="move", candidate=AFTER)
        b = request_params(card, kind="move", candidate="2026-01-25T10:00")
        results = self.race(lambda: command(card.pk, "anna", "decision", a),
                            lambda: command(card.pk, "anna", "decision", b))
        self.assertNotEqual(results[0][0], results[1][0])
        outcomes = [result for _, result in results]
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertEqual([item.code for item in outcomes if isinstance(item, InputError)], ["stale"])
        self.assertEqual(card.decisions.count(), 1)
        self.assertEqual(reviews(card).count(), 1)
        self.assertEqual(Notification.objects.count(), 1)

    def test_two_public_imports_create_one_card_one_task_set_and_one_application_per_release(self):
        with patch("procurement.source.read_package", side_effect=source_fixture):
            results = self.race(lambda: open_public("ocds-h6vhtk-051bce", "anna"),
                                lambda: open_public("ocds-h6vhtk-051bce", "anna"))
        self.assertNotEqual(results[0][0], results[1][0])
        card = Card.objects.get()
        self.assertEqual({result[0].pk for _, result in results}, {card.pk})
        self.assertEqual(sorted(result[1]["added"] for _, result in results), [0, 6])
        self.assertEqual(card.releases.count(), 6)
        self.assertEqual(card.tasks.count(), 4)
        self.assertEqual(card.events.filter(kind="source").count(), 1)

    def test_reconfirmation_on_another_connection_invalidates_the_plan_basis(self):
        card = open_demo("anna")
        import_update(card.pk, "anna")
        plan = preview(card.pk, "anna", AFTER)
        self.assertEqual(plan["effect"]["code"], "review")
        old_basis = request_params(card, kind="move", candidate=AFTER)
        price_params = request_params(card, amount="100.00", currency="GBP", valid_through="2026-01-28")

        def confirm_elsewhere():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    other_pid = cursor.fetchone()[0]
                command(card.pk, "ilya", "price", price_params)
                return other_pid
            finally:
                connections.close_all()

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            original_pid = cursor.fetchone()[0]
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertNotEqual(pool.submit(confirm_elsewhere).result(timeout=15), original_pid)
        with self.assertRaises(InputError) as error:
            command(card.pk, "anna", "decision", old_basis)
        self.assertEqual(error.exception.code, "stale")
        self.assertEqual(preview(card.pk, "anna", AFTER)["effect"]["code"], "covered")
        move(card, AFTER)
        self.assertFalse(reviews(card).exists())
        self.assertEqual(Notification.objects.count(), 0)

    def test_notification_exception_rolls_back_plan_event_review_and_command(self):
        card = open_demo("anna")
        import_update(card.pk, "anna")
        params = request_params(card, kind="move", candidate=AFTER)
        before_events = card.events.count()
        with patch("procurement.operations.Notification.objects.create", side_effect=RuntimeError("test rollback")):
            with self.assertRaisesMessage(RuntimeError, "test rollback"):
                command(card.pk, "anna", "decision", params)
        card.refresh_from_db()
        self.assertEqual(card.planned_submission_at, source_moment(BEFORE + "Z"))
        self.assertEqual(card.work_version, params["work_version"])
        self.assertEqual(card.tasks.get(kind="price").status, "confirmed")
        self.assertEqual(card.events.count(), before_events)
        self.assertEqual(card.decisions.count(), 0)
        self.assertFalse(reviews(card).exists())
        self.assertEqual(Notification.objects.count(), 0)
        self.assertTrue(command(card.pk, "anna", "decision", params)["decision_id"])
        self.assertEqual(Notification.objects.count(), 1)
