import uuid

from django.db import models
from django.db.models import Q


class Card(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ocid = models.CharField(max_length=32)
    mode = models.CharField(max_length=8, choices=[("public", "Публичный источник"), ("demo", "Демо")])
    demo_now = models.DateTimeField(null=True)
    demo_candidate = models.DateTimeField(null=True)
    planned_submission_at = models.DateTimeField(null=True)
    work_version = models.PositiveIntegerField(default=0)
    current = models.ForeignKey("Conditions", null=True, on_delete=models.PROTECT, related_name="+")
    checked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ocid"], condition=Q(mode="public"), name="one_public_card_per_process"),
        ]


class Publication(models.Model):
    source = models.CharField(max_length=20, default="Find a Tender")
    ocid = models.CharField(max_length=32)
    release_id = models.CharField(max_length=60)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "ocid", "release_id"], name="publication_identity"),
        ]


class ReleaseBody(models.Model):
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name="bodies")
    digest = models.CharField(max_length=64)
    body = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["publication", "digest"], name="publication_distinct_content"),
        ]


class CardRelease(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="releases")
    body = models.ForeignKey(ReleaseBody, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["card", "body"], name="release_body_applied_once"),
        ]


class Conditions(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="snapshots")
    official_submission_deadline = models.DateTimeField(null=True)
    official_questions_deadline = models.DateTimeField(null=True)
    details = models.JSONField()


class Task(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="tasks")
    kind = models.CharField(max_length=10)
    owner = models.CharField(max_length=8)
    status = models.CharField(max_length=14, default="open")
    # The other task deadlines are derived from the approved submission plan.
    deadline = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    completed_by = models.CharField(max_length=8, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["card", "kind"], name="one_task_per_kind"),
        ]


class PriceConfirmation(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="prices")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="GBP")
    price_valid_through = models.DateField()
    actor = models.CharField(max_length=8)
    at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0, currency="GBP"), name="positive_gbp_price"),
        ]


class Event(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=24)
    actor = models.CharField(max_length=8, blank=True)
    at = models.DateTimeField()
    conditions = models.ForeignKey(Conditions, null=True, on_delete=models.PROTECT)
    payload = models.JSONField()

    class Meta:
        ordering = ["-pk"]


class Decision(models.Model):
    event = models.OneToOneField(Event, on_delete=models.CASCADE)
    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="decisions")
    price = models.ForeignKey(PriceConfirmation, null=True, on_delete=models.PROTECT)
    old_plan = models.DateTimeField(null=True)
    new_plan = models.DateTimeField()
    kind = models.CharField(max_length=8)
    basis_digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["card", "basis_digest"], condition=Q(kind="keep"), name="keep_once_per_basis"),
        ]


class Review(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="reviews")
    decision = models.ForeignKey(Decision, on_delete=models.PROTECT)
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True)
    close_reason = models.CharField(max_length=30, blank=True)
    confirmation = models.ForeignKey(PriceConfirmation, null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task"], condition=Q(closed_at__isnull=True), name="one_open_review_per_task"),
        ]


class Notification(models.Model):
    review = models.OneToOneField(Review, on_delete=models.CASCADE, related_name="notification")
    recipient = models.CharField(max_length=8)
    at = models.DateTimeField()


class Command(models.Model):
    card = models.ForeignKey(Card, on_delete=models.CASCADE)
    key = models.UUIDField()
    digest = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["card", "key"], name="one_command_key_per_card"),
        ]
