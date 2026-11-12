"""Клиенты тестов для закрытых разделов: подписка Pro и администратор."""
from django.contrib.auth import get_user_model
from django.test import Client

from .access import grant_pro


class StaffClient(Client):
    """Входит администратором перед первым запросом. Если тест сам вошёл или вышел, его выбор не трогаем."""

    staff = True

    def _ensure(self):
        if not getattr(self, "_decided", False):
            self._decided = True
            name = "staff-tester" if self.staff else "pro-tester"
            user, _ = get_user_model().objects.get_or_create(username=name, defaults={"is_staff": self.staff})
            if not self.staff:
                grant_pro(user)
            super().force_login(user)

    def request(self, **request):
        self._ensure()
        return super().request(**request)

    def force_login(self, user, backend=None):
        self._decided = True
        return super().force_login(user, backend)

    def login(self, **credentials):
        self._decided = True
        return super().login(**credentials)

    def logout(self):
        self._decided = True
        return super().logout()


class ProClient(StaffClient):
    staff = False
