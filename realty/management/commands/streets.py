from django.core.management.base import BaseCommand

from realty import streets


class Command(BaseCommand):
    help = "Загрузить улицы Бишкека из OpenStreetMap: по ним проверяются объявления, где указана только улица"

    def handle(self, *args, **options):
        self.stdout.write(f"Улиц сохранено: {streets.download()}")
