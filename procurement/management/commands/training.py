import uuid

from django.core.management.base import BaseCommand, CommandError

from procurement.domain import InputError
from procurement.operations import apply_training, open_demo


class Command(BaseCommand):
    help = "Создать учебную карточку с открытыми вопросами или применить учебную редакцию."

    def add_arguments(self, parser):
        parser.add_argument("scenario", choices=["open-questions", "third", "shorter"])
        parser.add_argument("card", type=uuid.UUID, nargs="?")

    def handle(self, *args, **options):
        scenario, card_id = options["scenario"], options["card"]
        try:
            if scenario == "open-questions":
                if card_id:
                    raise CommandError("Для новой карточки идентификатор не нужен.")
                card = open_demo("anna", questions_sent=False)
                self.stdout.write(f"/cards/{card.pk}/")
                return
            if not card_id:
                raise CommandError("Укажите ID демонстрационной карточки из её адреса.")
            result = apply_training(card_id, scenario)
            self.stdout.write(str(result))
        except InputError as error:
            raise CommandError(str(error)) from error
