"""Графики на сервере: matplotlib рисует SVG, браузеру не нужен JavaScript.

Подсказки при наведении — обычные элементы <title> внутри SVG.
Текст остаётся текстом (svg.fonttype=none), поэтому шрифт задаёт CSS страницы.
"""
import hashlib
import html
import io
import re
from datetime import date

import matplotlib
import numpy as np
from django.core.cache import cache
from django.utils.safestring import mark_safe
from matplotlib.backends.backend_svg import FigureCanvasSVG
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, MaxNLocator

matplotlib.use("svg")
matplotlib.rcParams.update({
    "svg.fonttype": "none",
    "font.family": "DejaVu Sans",  # только для расчёта размеров; на странице текст набран шрифтом сайта
    "font.size": 12,
    "axes.edgecolor": "#c4c9ce",
    "axes.linewidth": 0.8,
    "axes.labelcolor": "#4a535c",
    "xtick.color": "#78818a",
    "ytick.color": "#78818a",
    "xtick.major.size": 0,
    "ytick.major.size": 0,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.spines.left": False,
    "axes.grid": False,
})

INK, INK2, INK3 = "#14181c", "#4a535c", "#78818a"
GRID, AXIS = "#e6e8ea", "#c4c9ce"
# Порядок цветов проверен на различимость при нарушениях цветового зрения; цвет закреплён за сущностью.
# Порядок проверен на различимость при нарушениях цветового зрения; у каждого графика есть таблица-двойник.
SERIES = ["#0f8f7a", "#e5602e", "#2f6fde", "#e3a008", "#7a5af8", "#d6409f"]
BLUE = SERIES[0]
SEQ = ["#22a45d", "#8cc63f", "#f5c518", "#f28c28", "#e03e3e"]  # цена: от дешёвого (зелёный) к дорогому (красный)
UP, DOWN, NEUTRAL = "#d03b3b", "#2a78d6", "#f0efec"  # выше рынка / ниже рынка / без отклонения
TTL = 3600


def num(value, digits=0):
    """1234.5 -> '1 234,5' (разделитель — неразрывный пробел, как принято в русском наборе)."""
    if value is None or (isinstance(value, float) and not np.isfinite(value)):
        return "—"
    text = f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")
    return text.replace("-", "−")


def _memo(fn):
    def wrapper(*args, **kwargs):
        key = "chart:" + fn.__name__ + ":" + hashlib.sha1(repr((args, sorted(kwargs.items()))).encode()).hexdigest()
        svg = cache.get(key)
        if svg is None:
            svg = fn(*args, **kwargs)
            cache.set(key, svg, TTL)
        return mark_safe(svg)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _figure(width, height, left=0.07, right=0.97, top=0.94, bottom=0.12):
    fig = Figure(figsize=(width / 72, height / 72))
    FigureCanvasSVG(fig)
    ax = fig.add_axes([left, bottom, right - left, top - bottom])
    ax.set_facecolor("none")
    fig.patch.set_alpha(0)
    return fig, ax


def _render(fig, label, tips=None):
    buf = io.StringIO()
    fig.savefig(buf, format="svg", transparent=True)
    svg = buf.getvalue()
    svg = svg[svg.index("<svg"):]
    svg = re.sub(r"<metadata>.*?</metadata>", "", svg, flags=re.S)
    svg = re.sub(r'<svg ([^>]*?)width="[^"]+" height="[^"]+"', r"<svg \1", svg, count=1)
    # График растягивается на ширину блока, но не больше чем в 1,35 раза: подписи крупнее, но не огромные.
    max_width = round(fig.get_size_inches()[0] * 72 * 1.35)
    svg = svg.replace("<svg ", f'<svg role="img" aria-label="{html.escape(label, quote=True)}" '
                               f'style="max-width:{max_width}px" ', 1)
    for gid, tip in (tips or {}).items():
        svg = svg.replace(f'<g id="{gid}">', f'<g id="{gid}"><title>{html.escape(tip)}</title>', 1)
    prefix = "c" + hashlib.sha1(svg.encode()).hexdigest()[:6]  # id не должны совпадать у разных SVG на странице
    svg = re.sub(r'id="([^"]+)"', rf'id="{prefix}\1"', svg)
    svg = re.sub(r'url\(#([^)]+)\)', rf'url(#{prefix}\1)', svg)
    svg = re.sub(r'href="#([^"]+)"', rf'href="#{prefix}\1"', svg)
    return svg


def _value_axis(ax, unit="", axis="y"):
    fmt = FuncFormatter(lambda v, _: num(v, 0 if abs(v) >= 100 or float(v).is_integer() else 1))
    target = ax.yaxis if axis == "y" else ax.xaxis
    target.set_major_formatter(fmt)
    target.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=3))
    ax.grid(True, axis=axis, color=GRID, linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)


@_memo
def line(series, unit="", width=760, height=300, label="Динамика"):
    """Линии во времени.

    series: список словарей {"name", "x": [даты или подписи], "y": [числа или None],
    необязательно "color", "dashed": True (прогноз), "lo"/"hi": границы интервала}.
    Подсказка показывает значение каждой точки. При двух и более рядах появляется легенда.
    """
    fig, ax = _figure(width, height, left=0.08, top=0.9 if len(series) > 1 else 0.96)
    tips = {}
    labels = None
    if series and series[0]["x"] and not isinstance(series[0]["x"][0], date):
        labels = list(dict.fromkeys(v for s in series for v in s["x"]))

    def xs(s):
        return [labels.index(v) for v in s["x"]] if labels else s["x"]

    for i, s in enumerate(series):
        color = s.get("color") or SERIES[i % len(SERIES)]
        x, y = xs(s), [np.nan if v is None else v for v in s["y"]]
        if s.get("lo") is not None and s.get("hi") is not None:
            ax.fill_between(x, s["lo"], s["hi"], color=color, alpha=0.14, linewidth=0, zorder=1)
        ax.plot(x, y, color=color, linewidth=2, linestyle=(0, (5, 3)) if s.get("dashed") else "-",
                solid_capstyle="round", label=s.get("name"), zorder=3)
        for j, (xv, yv) in enumerate(zip(x, y)):
            if np.isnan(yv):
                continue
            gid = f"p{i}_{j}"
            ax.plot([xv], [yv], marker="o", markersize=14, alpha=0, gid=gid, zorder=4)
            when = s["x"][j].strftime("%m.%Y") if isinstance(s["x"][j], date) else s["x"][j]
            extra = ""
            if s.get("lo") is not None and s.get("hi") is not None:
                extra = f" (интервал {num(s['lo'][j])}–{num(s['hi'][j])})"
            tips[gid] = f"{s.get('name') or ''} {when}: {num(yv, 1 if abs(yv) < 100 else 0)} {unit}{extra}".strip()
        valid = [(xv, yv) for xv, yv in zip(x, y) if not np.isnan(yv)]
        if valid and len(series) <= 4:
            xe, ye = valid[-1]
            ax.plot([xe], [ye], marker="o", markersize=8, color=color, markeredgecolor="white",
                    markeredgewidth=2, zorder=5)
    _value_axis(ax, unit)
    if labels:
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels(labels)
        step = max(1, len(labels) // 8)
        for k, tick in enumerate(ax.get_xticklabels()):
            tick.set_visible(k % step == 0)
    else:
        import matplotlib.dates as mdates
        locator = mdates.AutoDateLocator(minticks=3, maxticks=8)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: mdates.num2date(v).strftime("%m.%Y")))
    if len(series) > 1:
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncols=min(len(series), 5), frameon=False,
                  handlelength=1.6, columnspacing=1.4, fontsize=12, labelcolor=INK2, borderaxespad=0.1)
    return _render(fig, label, tips)


@_memo
def ranked(labels, values, unit="", ranges=None, highlight=None, width=760, row=26, label="Рейтинг"):
    """Горизонтальный рейтинг (порядок задаёт вызывающий код, первая строка — сверху).

    ranges: список (нижний, верхний) для каждой строки — рисуется тонкая полоса разброса (квартили)
    и точка значения вместо сплошного столбца. highlight: подпись, которую выделить цветом.
    """
    n = len(labels)
    height = max(n * row + 34, 90)
    fig, ax = _figure(width, height, left=0.24, right=0.9, top=1 - 6 / height, bottom=28 / height)
    tips = {}
    y = np.arange(n)
    muted = "#b9c0c7" if highlight else BLUE
    for i, (name, v) in enumerate(zip(labels, values)):
        color = BLUE if name == highlight else muted
        gid = f"b{i}"
        if ranges:
            lo, hi = ranges[i]
            ax.plot([lo, hi], [i, i], color="#bfe6db", linewidth=6, solid_capstyle="butt", zorder=2)
            ax.plot([v], [i], marker="o", markersize=8, color=color, markeredgecolor="white",
                    markeredgewidth=2, zorder=3, gid=gid)
            digits = 1 if abs(v) < 100 else 0  # аренда: 12,8 и 13,2 $/м² не должны стать одинаковыми 13
            tips[gid] = f"{name}: {num(v, digits)} {unit}, квартили {num(lo, digits)}–{num(hi, digits)}"
            ax.annotate(num(v, digits), (hi, i), xytext=(8, 0), textcoords="offset points", va="center",
                        fontsize=12, color=INK)
        else:
            ax.barh(i, v, height=0.62, color=color, zorder=2, gid=gid)
            digits = 1 if abs(v) < 100 and not float(v).is_integer() else 0  # счётчик 28 не должен выглядеть как 28,0
            tips[gid] = f"{name}: {num(v, digits)} {unit}"
            ax.annotate(num(v, digits), (v, i), xytext=(6 if v >= 0 else -6, 0),
                        textcoords="offset points", va="center", ha="left" if v >= 0 else "right",
                        fontsize=12, color=INK)
    ax.set_yticks(y)
    ax.set_yticklabels(labels, color=INK, fontsize=12)
    _value_axis(ax, unit, axis="x")
    if not ranges:
        lo, hi = min(min(values), 0), max(max(values), 0)
        pad = (hi - lo or 1) * 0.1
        ax.set_xlim(lo - pad if lo < 0 else 0, hi + pad)
        if lo < 0:
            ax.axvline(0, color=AXIS, linewidth=1, zorder=3)
    else:
        ax.margins(x=0.08)
    ax.set_ylim(n - 0.5, -0.5)
    return _render(fig, label, tips)


@_memo
def columns(labels, values, unit="", width=760, height=260, label="Распределение"):
    """Столбцы по упорядоченным категориям. Значение подписано над каждым столбцом."""
    fig, ax = _figure(width, height, left=0.07, top=0.92)
    tips = {}
    x = np.arange(len(labels))
    bar_w = min(0.7, 30 / (width * 0.9 / max(len(labels), 1)))  # столбец не толще 30 px
    for i, (name, v) in enumerate(zip(labels, values)):
        gid = f"c{i}"
        ax.bar(i, v, width=bar_w, color=BLUE, zorder=2, gid=gid)
        tips[gid] = f"{name}: {num(v)} {unit}"
        ax.annotate(num(v), (i, v), xytext=(0, 4), textcoords="offset points", ha="center", fontsize=12, color=INK)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, color=INK2)
    _value_axis(ax, unit)
    ax.spines["bottom"].set_visible(True)
    return _render(fig, label, tips)


@_memo
def histogram(values, bins=30, unit="", marks=None, width=760, height=240, label="Распределение"):
    """Гистограмма. marks: {подпись: значение} — вертикальные линии, например медиана."""
    fig, ax = _figure(width, height, left=0.07, top=0.9)
    counts, edges = np.histogram(values, bins=bins)
    tips = {}
    for i, c in enumerate(counts):
        gid = f"h{i}"
        ax.bar(edges[i], c, width=(edges[i + 1] - edges[i]) * 0.92, align="edge", color=BLUE, zorder=2, gid=gid)
        tips[gid] = f"{num(edges[i])}–{num(edges[i + 1])} {unit}: {num(int(c))} шт."
    for name, v in (marks or {}).items():
        ax.axvline(v, color=INK, linewidth=1.2, zorder=3)
        ax.annotate(f"{name} {num(v)}", (v, 1), xycoords=("data", "axes fraction"), xytext=(5, 2),
                    textcoords="offset points", fontsize=12, color=INK)
    _value_axis(ax)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: num(v)))
    ax.spines["bottom"].set_visible(True)
    return _render(fig, label, tips)


@_memo
def contributions(labels, values, unit="", width=760, row=26, label="Вклад признаков"):
    """Вклад признаков в оценку: вправо (красный) цена выше, влево (синий) ниже."""
    n = len(labels)
    height = max(n * row + 30, 90)
    fig, ax = _figure(width, height, left=0.3, right=0.92, top=1 - 6 / height, bottom=26 / height)
    tips = {}
    for i, (name, v) in enumerate(zip(labels, values)):
        gid = f"v{i}"
        ax.barh(i, v, height=0.62, color=UP if v >= 0 else DOWN, zorder=2, gid=gid)
        sign = "+" if v > 0 else ""
        tips[gid] = f"{name}: {sign}{num(v, 1)} {unit}"
        ax.annotate(f"{sign}{num(v)}", (v, i), xytext=(6 if v >= 0 else -6, 0), textcoords="offset points",
                    va="center", ha="left" if v >= 0 else "right", fontsize=12, color=INK)
    ax.set_yticks(np.arange(n))
    ax.set_yticklabels(labels, color=INK, fontsize=12)
    ax.axvline(0, color=AXIS, linewidth=1, zorder=3)
    _value_axis(ax, unit, axis="x")
    ax.margins(x=0.18)
    ax.set_ylim(n - 0.5, -0.5)
    return _render(fig, label, tips)


@_memo
def scatter(x, y, unit="", width=520, height=420, diagonal=True, label="Факт и оценка"):
    """Точки: например, оценка модели против цены. diagonal — линия идеального совпадения."""
    fig, ax = _figure(width, height, left=0.13, top=0.96, bottom=0.11)
    ax.scatter(x, y, s=16, color=BLUE, alpha=0.45, linewidths=0, zorder=2)
    if diagonal and len(x):
        lo, hi = min(min(x), min(y)), max(max(x), max(y))
        ax.plot([lo, hi], [lo, hi], color=INK3, linewidth=1, zorder=1)
    _value_axis(ax)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: num(v)))
    ax.grid(True, axis="x", color=GRID, linewidth=0.8, zorder=0)
    ax.spines["bottom"].set_visible(True)
    return _render(fig, label)


def quantile_scale(values, palette=None):
    """Квантильная шкала по видимым данным (FR-03): возвращает (границы, функция value -> цвет)."""
    palette = palette or SEQ
    arr = np.asarray([v for v in values if v is not None], dtype=float)
    if not len(arr):
        return [], lambda v: palette[0]
    k = len(palette)
    cuts = [float(np.quantile(arr, i / k)) for i in range(1, k)]

    def color(v):
        return palette[sum(1 for c in cuts if v > c)]

    return [float(arr.min())] + cuts + [float(arr.max())], color


def heat_cell(value, vmin, vmax):
    """Фон и цвет текста для ячейки тепловой таблицы (матрица «район × комнаты»)."""
    if value is None or vmax <= vmin:
        return "transparent", INK
    step = min(int((value - vmin) / (vmax - vmin) * len(SEQ)), len(SEQ) - 1)
    return SEQ[step], "#ffffff" if step == len(SEQ) - 1 else INK
