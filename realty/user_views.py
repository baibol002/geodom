from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from assistant.vision import LABELS

from . import user_listings
from .models import Property


def signup(request):
    form = UserCreationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        login(request, form.save())
        messages.success(request, "Готово, вы вошли. Теперь можно выставить объявление.")
        return redirect("my_listings")
    return render(request, "registration/signup.html", {"form": form})


@login_required
def my_listings(request):
    listings = Property.objects.filter(owner=request.user).prefetch_related("photos").order_by("-first_seen_at")
    return render(request, "realty/my_listings.html", {"listings": listings})


def _form_page(request, prop=None):
    form = user_listings.UserListingForm(request.POST or None, request.FILES or None,
                                         initial=user_listings.initial_from(prop) if prop else None)
    advice = None
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        advice = user_listings.recommend(data)
        wants_check = request.POST.get("action") == "check"
        if not wants_check and (not user_listings.far_from_market(advice) or data.get("confirm_price")):
            listing, reason, verdict = user_listings.save(request.user, data, data.get("photos") or [], prop)
            if listing:
                messages.success(request, "Объявление сохранено и уже на карте." if prop is None else "Изменения сохранены.")
                if verdict and verdict["code"] != data.get("condition") and data.get("condition") != "unknown":
                    messages.warning(request, f"По фото ремонт похож на «{verdict['label']}», а выбрано "
                                              f"«{listing.get_condition_display().lower()}». Проверьте поле «Ремонт».")
                return redirect("listing", listing.pk)
            form.add_error(None, reason)
    return render(request, "realty/listing_form.html", {
        "form": form, "prop": prop, "advice": advice, "far": user_listings.far_from_market(advice),
        "warn_pct": user_listings.PRICE_WARN_PCT, "labels": LABELS})


@login_required
def listing_add(request):
    return _form_page(request)


@login_required
def listing_edit(request, pk):
    return _form_page(request, get_object_or_404(Property, pk=pk, owner=request.user))


@login_required
@require_POST
def listing_delete(request, pk):
    user_listings.delete(get_object_or_404(Property, pk=pk, owner=request.user))
    messages.success(request, "Объявление удалено.")
    return redirect("my_listings")
