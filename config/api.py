from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_handler


def error(code, message, status=400):
    return Response({"code": code, "message": message}, status=status)


def exception_handler(exc, context):
    """Раздел 14 ТЗ: ошибка API — объект с полями code и message и кодом HTTP 4xx."""
    response = drf_handler(exc, context)
    if response is not None:
        code = getattr(exc, "default_code", "error")
        detail = response.data.get("detail") if isinstance(response.data, dict) else None
        response.data = {"code": code, "message": str(detail or response.data)}
    return response
