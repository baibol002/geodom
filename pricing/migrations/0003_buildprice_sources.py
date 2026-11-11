from django.db import migrations

# Цены из открытых источников, найденные 06.11.2026. Разброс между продавцами сохранён как нижняя и верхняя граница.
# Арматуру и кладку блока в бишкекских прайсах найти не удалось: цена пустая, расчёт прямо говорит, что её нет.
PRICES = [
    ("brick", "Кирпич керамический", "шт", 9, 15, "stroymag-bishkek.com, megamaster.kg",
     "https://megamaster.kg/collection/kirpich", "2025"),
    ("block", "Блок 390×190×190 мм", "шт", 69, 69, "объявления lalafo.kg",
     "https://lalafo.kg/bishkek/vse-dlya-stroitelstva-i-remonta/kirpich/kirpichi", "2025"),
    ("cement", "Цемент М500–М600", "т", 7800, 8800, "объявления lalafo.kg (390–400 сом за мешок 50 кг), stroydom.kg (440 сом)",
     "https://stroydom.kg/", "2025"),
    ("concrete", "Бетон М200 для фундамента", "м³", 4274, 4750, "aviastal.kg, объявления lalafo.kg",
     "https://aviastal.kg/stroitelnye-materialy/beton", "2025"),
    ("concrete_slab", "Бетон М300 для перекрытий", "м³", 4986, 4986, "aviastal.kg",
     "https://aviastal.kg/stroitelnye-materialy/beton", "2025"),
    ("rebar", "Арматура", "т", None, None, "", "", ""),
    ("roof", "Металлочерепица, материал", "м²", 585, 1080, "metallprofil.kg",
     "https://metallprofil.kg/shop/catalog/krovlya/metallocherepitsa/", "2025"),
    ("laying", "Работа: кладка кирпича", "шт", 9.9, 9.9, "прайс работ oir.kg",
     "https://oir.kg/oir-ceny-na-stroitelnye-raboty-2023/", "2025"),
    ("block_laying", "Работа: кладка блока", "шт", None, None, "", "", ""),
]


def seed(apps, schema_editor):
    BuildPrice = apps.get_model("pricing", "BuildPrice")
    for code, name, unit, low, high, source, url, as_of in PRICES:
        BuildPrice.objects.update_or_create(code=code, defaults={
            "name": name, "unit": unit, "low": low, "high": high, "source": source, "url": url, "as_of": as_of})


def unseed(apps, schema_editor):
    apps.get_model("pricing", "BuildPrice").objects.filter(code__in=[p[0] for p in PRICES]).delete()


class Migration(migrations.Migration):
    dependencies = [("pricing", "0002_buildprice")]
    operations = [migrations.RunPython(seed, unseed)]
