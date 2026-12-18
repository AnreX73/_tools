"""
shop/pricing.py

Пересчёт цен по курсу валюты.

Правила:
  * у товара в валютной категории хранится базовая цена в валюте
    (`Product.base_price`);
  * рублёвая цена считается как
        base_price × курс × (1 + наценка категории / 100);
  * результат округляется до копейки (ROUND_HALF_UP);
  * пересчёт всегда идёт от базовой цены, поэтому повторный запуск
    не меняет результат.

Модуль не зависит от админки: формулу, предпросмотр и применение
можно тестировать отдельно.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from .models import Category, Currency, Product

CENT = Decimal("0.01")
BASE_QUANT = Decimal("0.0001")
MAX_PRICE = Decimal("9999999999.99")
MAX_BASE = Decimal("99999999.9999")
PERCENT = Decimal(100)
ONE = Decimal(1)

PREVIEW_LIMIT = 200


# ---------------------------------------------------------------------------
# Формулы
# ---------------------------------------------------------------------------
def _as_decimal(value, label: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{label} должна быть числом") from exc
    if not number.is_finite():
        raise ValueError(f"{label} должна быть числом")
    return number


def compute_price(
    base_price: Decimal | str | int,
    rate: Decimal | str | int,
    markup_percent: Decimal | str | int | None = 0,
) -> Decimal:
    """Рублёвая цена из базовой: base × курс × (1 + наценка / 100)."""
    base = _as_decimal(base_price, "базовая цена")
    rate_value = _as_decimal(rate, "курс")
    markup = _as_decimal(markup_percent or 0, "наценка")

    if base < 0:
        raise ValueError("базовая цена не может быть отрицательной")
    if rate_value <= 0:
        raise ValueError("курс должен быть больше нуля")
    if markup < 0:
        raise ValueError("наценка не может быть отрицательной")

    total = base * rate_value * (ONE + markup / PERCENT)
    price = total.quantize(CENT, rounding=ROUND_HALF_UP)
    if price > MAX_PRICE:
        raise ValueError("цена слишком большая")
    return price


def derive_base_price(
    price: Decimal | str | int | None,
    rate: Decimal | str | int,
    markup_percent: Decimal | str | int | None = 0,
) -> Decimal | None:
    """Обратная формула: базовая цена из текущей рублёвой."""
    if price is None:
        return None
    price_value = _as_decimal(price, "цена")
    rate_value = _as_decimal(rate, "курс")
    markup = _as_decimal(markup_percent or 0, "наценка")

    if price_value < 0:
        raise ValueError("цена не может быть отрицательной")
    if rate_value <= 0:
        raise ValueError("курс должен быть больше нуля")
    if markup < 0:
        raise ValueError("наценка не может быть отрицательной")

    factor = rate_value * (ONE + markup / PERCENT)
    base = (price_value / factor).quantize(BASE_QUANT, rounding=ROUND_HALF_UP)
    if base > MAX_BASE:
        raise ValueError("базовая цена слишком большая")
    return base


# ---------------------------------------------------------------------------
# Данные для страниц админки
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PriceChange:
    product_id: int
    sku: str
    name: str
    old_price: Decimal | None
    new_price: Decimal


@dataclass(frozen=True)
class BasePriceChange:
    product_id: int
    sku: str
    name: str
    price: Decimal | None
    new_base_price: Decimal
    new_price: Decimal


@dataclass
class RecalcPreview:
    changes: list[PriceChange] = field(default_factory=list)
    unchanged: int = 0
    changed: int = 0
    total: int = 0
    missing_base: list[str] = field(default_factory=list)
    truncated: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(self.changed)


@dataclass
class FillPreview:
    changes: list[BasePriceChange] = field(default_factory=list)
    missing_price: list[str] = field(default_factory=list)
    total: int = 0
    truncated: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)


def category_uses_currency(category: Category | None) -> bool:
    return bool(category is not None and category.currency_id)


def pegged_products(*, category: Category | None = None, currency: Currency | None = None):
    """Товары, у которых есть базовая цена и валюта у категории."""
    qs = (
        Product.objects
        .filter(category__currency__isnull=False, base_price__isnull=False)
        .select_related("category")
        .order_by("sku")
    )
    if category is not None:
        qs = qs.filter(category=category)
    if currency is not None:
        qs = qs.filter(category__currency=currency)
    return qs


def _currencies() -> dict[int, Currency]:
    return {currency.pk: currency for currency in Currency.objects.all()}


def _missing_base(*, category: Category | None = None, currency: Currency | None = None):
    """Активные товары валютных категорий без базовой цены."""
    qs = Product.objects.filter(
        category__currency__isnull=False,
        is_active=True,
        base_price__isnull=True,
    )
    if category is not None:
        qs = qs.filter(category=category)
    if currency is not None:
        qs = qs.filter(category__currency=currency)
    return list(qs.order_by("sku").values_list("sku", flat=True))


def preview_recalc(
    *,
    category: Category | None = None,
    currency: Currency | None = None,
    limit: int | None = PREVIEW_LIMIT,
) -> RecalcPreview:
    """Считает новые цены, ничего не записывая в базу."""
    currencies = _currencies()
    result = RecalcPreview()
    for product in pegged_products(category=category, currency=currency).iterator():
        rate_currency = currencies.get(product.category.currency_id)
        if rate_currency is None:
            continue
        result.total += 1
        new_price = compute_price(
            product.base_price, rate_currency.rate, product.category.markup_percent,
        )
        if new_price == product.price:
            result.unchanged += 1
            continue
        result.changed += 1
        if limit is None or len(result.changes) < limit:
            result.changes.append(PriceChange(
                product_id=product.pk,
                sku=product.sku,
                name=product.name,
                old_price=product.price,
                new_price=new_price,
            ))
        else:
            result.truncated = True

    result.missing_base = _missing_base(category=category, currency=currency)
    return result


def apply_recalc(
    *,
    category: Category | None = None,
    currency: Currency | None = None,
) -> list[Product]:
    """Атомарно пересчитывает цены. Возвращает изменённые товары."""
    currencies = _currencies()
    now = timezone.now()
    updated: list[Product] = []

    with transaction.atomic():
        products = list(
            pegged_products(category=category, currency=currency).select_for_update()
        )
        for product in products:
            rate_currency = currencies.get(product.category.currency_id)
            if rate_currency is None:
                continue
            new_price = compute_price(
                product.base_price, rate_currency.rate, product.category.markup_percent,
            )
            if new_price == product.price:
                continue
            product.price = new_price
            product.updated_at = now
            updated.append(product)

        if updated:
            Product.objects.bulk_update(
                updated, ["price", "updated_at"], batch_size=500,
            )

    return updated


def recalculate_category(category: Category) -> list[Product]:
    """Пересчёт одной категории — после смены наценки или валюты."""
    if not category_uses_currency(category):
        return []
    return apply_recalc(category=category)


# ---------------------------------------------------------------------------
# Заполнение базовых цен из текущих рублёвых
# ---------------------------------------------------------------------------
def preview_fill_base_prices(
    category: Category,
    *,
    limit: int | None = PREVIEW_LIMIT,
) -> FillPreview:
    """Предпросмотр: base = текущая цена / (курс × (1 + наценка / 100))."""
    if category.currency_id is None:
        raise ValueError("У категории не выбрана валюта.")
    rate_currency = category.currency
    result = FillPreview()

    products = (
        Product.objects
        .filter(category=category, base_price__isnull=True)
        .order_by("sku")
    )
    for product in products:
        if product.price is None:
            result.missing_price.append(product.sku)
            continue
        result.total += 1
        base_price = derive_base_price(
            product.price, rate_currency.rate, category.markup_percent,
        )
        new_price = compute_price(
            base_price, rate_currency.rate, category.markup_percent,
        )
        if limit is None or len(result.changes) < limit:
            result.changes.append(BasePriceChange(
                product_id=product.pk,
                sku=product.sku,
                name=product.name,
                price=product.price,
                new_base_price=base_price,
                new_price=new_price,
            ))
        else:
            result.truncated = True

    return result


def apply_fill_base_prices(category: Category) -> list[Product]:
    """Записывает базовые цены, рассчитанные из текущих рублёвых."""
    if category.currency_id is None:
        raise ValueError("У категории не выбрана валюта.")
    rate_currency = category.currency
    now = timezone.now()
    updated: list[Product] = []

    with transaction.atomic():
        products = list(
            Product.objects
            .select_for_update()
            .filter(category=category, base_price__isnull=True)
        )
        for product in products:
            if product.price is None:
                continue
            base_price = derive_base_price(
                product.price, rate_currency.rate, category.markup_percent,
            )
            product.base_price = base_price
            product.price = compute_price(
                base_price, rate_currency.rate, category.markup_percent,
            )
            product.updated_at = now
            updated.append(product)

        if updated:
            Product.objects.bulk_update(
                updated, ["base_price", "price", "updated_at"], batch_size=500,
            )

    return updated
