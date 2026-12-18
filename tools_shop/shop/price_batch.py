"""
shop/price_batch.py

Пакетное редактирование цен категории через Excel.

Сценарий:
  * админ скачивает xlsx с товарами конечной категории;
  * меняет только колонку «Цена»;
  * загружает файл обратно;
  * админка проверяет строки, показывает предпросмотр и применяет цены.

В файле три колонки: «Название товара», «Артикул», «Цена». Сопоставление
идёт по артикулу: он уникален в базе. Название нужно только для сверки.

Пустая ячейка цены означает «оставить текущую цену». Так выгрузка скрытых
товаров без цены не сбрасывает ничего случайно. Цена 0 допустима.

Формулы в файле допустимы: читаются сохранённые Excel результаты, а не текст
формул. Если формула ещё не рассчитана, строка отклоняется. Лишние колонки
игнорируются, цена берётся только из колонки «Цена». Результаты формул
округляются до двух знаков после запятой.

Валютные категории (Category.currency) этим инструментом не правятся: их
цена считается по курсу, поэтому экспорт и импорт для них блокируются.

Модуль не зависит от админки: экспорт, разбор, сохранение предпросмотра в
сессии и применение изменений можно тестировать отдельно.
"""
# pyright: reportGeneralTypeIssues=false, reportAttributeAccessIssue=false, reportArgumentType=false
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from typing import Any, Iterable, Mapping
from zipfile import BadZipFile

from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from .models import Category, Product

EXPORT_HEADERS = ("Название товара", "Артикул", "Цена")

MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_ROWS = 20_000
HEADER_SCAN_LIMIT = 20
CENT = Decimal("0.01")
# Product.price: max_digits=12, decimal_places=2.
MAX_PRICE = Decimal("9999999999.99")

PENDING_SESSION_KEY = "shop_price_import"
PENDING_TTL = timedelta(minutes=30)
MAX_PENDING_IMPORTS = 5

_HEADER_ALIASES = {
    "name": {
        "название товара",
        "название",
        "наименование",
        "наименование товара",
        "товар",
    },
    "sku": {
        "артикул",
        "артикул товара",
        "sku",
        "код",
    },
    "price": {
        "цена",
        "цена руб",
        "цена рублей",
        "цена за единицу",
        "стоимость",
    },
}


class PriceImportError(Exception):
    """Ошибка файла целиком: не тот формат, нет колонок, файл повреждён."""


@dataclass
class PriceChange:
    row: int
    sku: str
    name: str
    old_price: Decimal | None
    new_price: Decimal
    was_rounded: bool = False


@dataclass
class PriceRowError:
    row: int
    sku: str
    message: str


@dataclass
class HeaderMatch:
    mapping: dict[str, int | None]
    price_header: str
    price_letter: str


@dataclass
class RawRow:
    row: int
    name: str
    sku: str
    price: Any
    price_formula: bool
    price_type: str
    sku_formula: bool
    sku_type: str


@dataclass
class PriceImportResult:
    changes: list[PriceChange] = field(default_factory=list)
    errors: list[PriceRowError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing_products: list[str] = field(default_factory=list)
    unchanged: int = 0
    total_rows: int = 0
    rounded: int = 0
    filename: str = ""
    price_column: str = ""
    price_column_letter: str = ""

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)


# ---------------------------------------------------------------------------
# Строки и числа
# ---------------------------------------------------------------------------
def _cell_text(value: Any) -> str:
    """Текст из ячейки Excel без потери артикулов, записанных числом."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, "f").rstrip("0").rstrip(".")
    return str(value).replace("\xa0", " ")


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", _cell_text(value)).strip()


def _norm_name(value: Any) -> str:
    return _clean_text(value).casefold().replace("ё", "е")


def _header_key(value: Any) -> str:
    text = _clean_text(value).lower().replace("ё", "е")
    text = re.sub(r"\([^)]*\)", " ", text)
    text = text.replace("₽", " ").replace("руб.", "руб")
    text = text.replace(",", " ")
    return re.sub(r"\s+", " ", text).strip(" :.")


def _duplicate_header_message(label: str, row: list[Any], indices: list[int]) -> str:
    columns = ", ".join(
        f"«{_clean_text(row[index])}» ({get_column_letter(index + 1)})"
        for index in indices
    )
    return (
        f"В файле несколько колонок с {label}: {columns}. "
        "Оставьте одну колонку и загрузите файл снова."
    )


def _match_header(row: list[Any]) -> HeaderMatch | None:
    """Индексы колонок по строке заголовков. Нужны хотя бы артикул и цена."""
    matches: dict[str, list[int]] = {"name": [], "sku": [], "price": []}
    for index, value in enumerate(row):
        key = _header_key(value)
        if not key:
            continue
        for field_name, aliases in _HEADER_ALIASES.items():
            if key in aliases:
                matches[field_name].append(index)
                break

    if not matches["sku"] or not matches["price"]:
        return None
    if len(matches["sku"]) > 1:
        raise PriceImportError(
            _duplicate_header_message("артикулом", row, matches["sku"])
        )
    if len(matches["price"]) > 1:
        raise PriceImportError(
            _duplicate_header_message("ценой", row, matches["price"])
        )

    price_index = matches["price"][0]
    return HeaderMatch(
        mapping={
            "name": matches["name"][0] if matches["name"] else None,
            "sku": matches["sku"][0],
            "price": price_index,
        },
        price_header=_clean_text(row[price_index]) or "Цена",
        price_letter=get_column_letter(price_index + 1),
    )


def _row_is_blank(row: Iterable[Any]) -> bool:
    for value in row:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return False
    return True


def _validate_price(value: Decimal, *, round_extra_decimals: bool = False) -> Decimal:
    if not value.is_finite():
        raise ValueError("цена должна быть числом")
    if value < 0:
        raise ValueError("цена не может быть отрицательной")
    if value > MAX_PRICE:
        raise ValueError("цена слишком большая")
    rounded = value.quantize(CENT, rounding=ROUND_HALF_UP)
    # Excel хранит числа как float. Отсекаем реальные третьи знаки, но
    # не придираемся к артефактам вроде 0.30000000000000004.
    if not round_extra_decimals and abs(value - rounded) > Decimal("0.000001"):
        raise ValueError("не больше двух знаков после запятой")
    return rounded


def _decimal_from_value(value: Any) -> Decimal | None:
    """Цена из ячейки как Decimal, без проверки количества знаков."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("цена должна быть числом")
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError("цена должна быть числом") from exc

    text = _cell_text(value).strip()
    if not text:
        return None

    text = text.replace("\xa0", " ")
    text = re.sub(r"(?i)(руб\.?|р\.?|₽|rub|rur)", "", text)
    text = text.replace(" ", "")
    if not text:
        raise ValueError("цена должна быть числом")

    if "," in text and "." in text:
        # Последний разделитель считаем десятичным, другой — разрядами.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")

    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("цена должна быть числом") from exc


def parse_price_details(
    value: Any,
    *,
    round_extra_decimals: bool = False,
) -> tuple[Decimal | None, bool]:
    """
    Цена и признак того, что результат формулы пришлось округлить.

    Пустая ячейка -> (None, False).
    """
    raw = _decimal_from_value(value)
    if raw is None:
        return None, False
    rounded = _validate_price(raw, round_extra_decimals=round_extra_decimals)
    was_rounded = abs(raw - rounded) > Decimal("0.000001")
    return rounded, was_rounded


def parse_price(value: Any) -> Decimal | None:
    """
    Цена из ячейки или строки. Понимает «1 234,56 ₽», «1234.56» и пустое.

    Пустая ячейка -> None (значит «не менять»).
    """
    return parse_price_details(value)[0]


# ---------------------------------------------------------------------------
# Экспорт
# ---------------------------------------------------------------------------
def _ensure_fixed_prices(category: Category) -> None:
    """В валютной категории цену нельзя править вручную — она производная."""
    if category.currency_id:
        raise PriceImportError(
            "Категория привязана к курсу: цены считаются автоматически. "
            "Правьте базовые цены товаров на странице «Цены по курсу»."
        )


def _leaf_products(category: Category):
    if category.numchild:
        raise PriceImportError(
            "Пакетное редактирование цен доступно только для конечных категорий."
        )
    _ensure_fixed_prices(category)
    return Product.objects.filter(category=category).order_by("name", "sku")


def _sheet_title(name: str) -> str:
    title = re.sub(r"[\[\]:*?/\\]", " ", name or "")
    title = re.sub(r"\s+", " ", title).strip() or "Цены"
    return title[:31]


def export_filename(category: Category) -> str:
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    slug = re.sub(r"[^a-z0-9-]+", "-", (category.slug or "").lower()).strip("-")
    slug = slug or f"category-{category.pk}"
    return f"ceny_{slug}_{stamp}.xlsx"


def build_price_workbook(category: Category) -> bytes:
    """xlsx с товарами конечной категории. Первая строка — заголовки."""
    products = _leaf_products(category)

    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_title(category.name)
    ws.append(list(EXPORT_HEADERS))

    for row_number, product in enumerate(products.iterator(), start=2):
        name_cell = ws.cell(row=row_number, column=1, value=product.name)
        # Защита от трактовки названия как формулы Excel.
        name_cell.data_type = "s"
        name_cell.alignment = Alignment(wrap_text=True, vertical="top")

        sku_cell = ws.cell(row=row_number, column=2, value=str(product.sku))
        sku_cell.data_type = "s"
        sku_cell.number_format = "@"
        sku_cell.alignment = Alignment(vertical="top")

        price_cell = ws.cell(row=row_number, column=3)
        if product.price is not None:
            price_cell.value = float(product.price)
        price_cell.number_format = "#,##0.00"
        price_cell.alignment = Alignment(vertical="top")

    header_fill = PatternFill("solid", fgColor="26333A")
    header_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:C{max(ws.max_row, 1)}"
    ws.column_dimensions["A"].width = 70
    ws.column_dimensions["B"].width = 24
    ws.column_dimensions["C"].width = 16
    ws.row_dimensions[1].height = 22

    buffer = BytesIO()
    wb.save(buffer)
    wb.close()
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Импорт
# ---------------------------------------------------------------------------
def _read_upload(uploaded: Any) -> bytes:
    name = (getattr(uploaded, "name", "") or "").lower()
    if not name.endswith(".xlsx"):
        raise PriceImportError("Нужен файл Excel в формате .xlsx.")
    size = getattr(uploaded, "size", None)
    if size is not None and size > MAX_FILE_SIZE:
        raise PriceImportError("Файл больше 10 МБ.")
    data = uploaded.read()
    if not data:
        raise PriceImportError("Файл пуст.")
    if len(data) > MAX_FILE_SIZE:
        raise PriceImportError("Файл больше 10 МБ.")
    return data


def _cell_at(row: tuple[Any, ...], index: int | None):
    if index is None or index >= len(row):
        return None
    return row[index]


def _read_raw_rows(data: bytes) -> tuple[list[RawRow], HeaderMatch]:
    try:
        # Два прохода: значения (кэш формул Excel) и сами формулы. Второй
        # нужен, чтобы отличить пустую ячейку от нерассчитанной формулы.
        values_wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
        formulas_wb = load_workbook(BytesIO(data), read_only=True, data_only=False)
    except (InvalidFileException, BadZipFile, KeyError, OSError, ValueError) as exc:
        raise PriceImportError(
            "Не удалось прочитать файл. Убедитесь, что это корректный .xlsx "
            "и файл не защищён паролем."
        ) from exc

    rows: list[RawRow] = []
    header: HeaderMatch | None = None
    try:
        for values_sheet, formulas_sheet in zip(
            values_wb.worksheets, formulas_wb.worksheets
        ):
            for row_number, (value_row, formula_row) in enumerate(
                zip(
                    values_sheet.iter_rows(),
                    formulas_sheet.iter_rows(),
                ),
                start=1,
            ):
                if header is None:
                    header = _match_header([cell.value for cell in value_row])
                    if header is not None:
                        continue
                    if row_number >= HEADER_SCAN_LIMIT:
                        break
                    continue

                mapping = header.mapping
                values = [cell.value for cell in value_row]
                if _row_is_blank(values):
                    continue

                name_cell = _cell_at(value_row, mapping.get("name"))
                sku_cell = _cell_at(value_row, mapping["sku"])
                price_cell = _cell_at(value_row, mapping["price"])
                sku_formula_cell = _cell_at(formula_row, mapping["sku"])
                price_formula_cell = _cell_at(formula_row, mapping["price"])

                rows.append(
                    RawRow(
                        row=row_number,
                        name=_clean_text(name_cell.value if name_cell else None),
                        sku=_clean_text(sku_cell.value if sku_cell else None),
                        price=price_cell.value if price_cell else None,
                        price_formula=bool(
                            price_formula_cell
                            and price_formula_cell.data_type == "f"
                        ),
                        price_type=price_cell.data_type if price_cell else "n",
                        sku_formula=bool(
                            sku_formula_cell and sku_formula_cell.data_type == "f"
                        ),
                        sku_type=sku_cell.data_type if sku_cell else "n",
                    )
                )
                if len(rows) > MAX_ROWS:
                    raise PriceImportError(
                        f"В файле больше {MAX_ROWS} строк — разделите его на части."
                    )
            if header is not None:
                break
    finally:
        values_wb.close()
        formulas_wb.close()

    if header is None:
        raise PriceImportError(
            "В файле не найдены колонки «Артикул» и «Цена». "
            "Скачайте файл заново и меняйте только цену."
        )
    return rows, header


def _build_result(
    category: Category,
    raw_rows: list[RawRow],
    header: HeaderMatch,
    filename: str,
) -> PriceImportResult:
    result = PriceImportResult(
        filename=filename,
        price_column=header.price_header,
        price_column_letter=header.price_letter,
    )
    db_products = {
        product.sku: product
        for product in Product.objects.filter(category=category)
    }

    unknown_skus = {
        row.sku for row in raw_rows
        if row.sku and row.sku not in db_products
    }
    foreign_products = {}
    if unknown_skus:
        foreign_products = {
            product.sku: product
            for product in Product.objects.filter(sku__in=unknown_skus).select_related("category")
        }

    seen: dict[str, int] = {}
    for row in raw_rows:
        result.total_rows += 1
        row_number = row.row

        if row.sku_type == "e":
            if row.sku_formula:
                message = f"формула артикула вернула ошибку {row.sku}"
            else:
                message = f"ячейка артикула содержит ошибку {row.sku}"
            result.errors.append(PriceRowError(row_number, row.sku, message))
            continue
        if row.sku_formula and not row.sku:
            if row.sku_type == "str":
                message = "формула артикула вернула пустое значение"
            else:
                message = (
                    "формула артикула не рассчитана — откройте файл в Excel, "
                    "нажмите F9 и сохраните"
                )
            result.errors.append(PriceRowError(row_number, "", message))
            continue
        if not row.sku:
            result.errors.append(PriceRowError(row_number, "", "не указан артикул"))
            continue
        if row.sku in seen:
            result.errors.append(
                PriceRowError(
                    row_number,
                    row.sku,
                    f"артикул уже указан в строке {seen[row.sku]}",
                )
            )
            continue
        seen[row.sku] = row_number

        if row.sku not in db_products:
            other = foreign_products.get(row.sku)
            if other is not None:
                message = f"артикул относится к категории «{other.category.name}»"
            else:
                message = "артикул не найден в базе"
            result.errors.append(PriceRowError(row_number, row.sku, message))
            continue

        product = db_products[row.sku]
        if row.name and _norm_name(row.name) != _norm_name(product.name):
            if len(result.warnings) < 10:
                result.warnings.append(
                    f"Строка {row_number}: название в файле не совпадает с названием "
                    "в базе — цена будет обновлена по артикулу."
                )

        if row.price_type == "e":
            if row.price_formula:
                message = f"формула цены вернула ошибку {row.price}"
            else:
                message = f"ячейка цены содержит ошибку {row.price}"
            result.errors.append(PriceRowError(row_number, row.sku, message))
            continue
        if row.price_formula and row.price is None:
            if row.price_type == "str":
                if len(result.warnings) < 10:
                    result.warnings.append(
                        f"Строка {row_number}: формула цены вернула пустое "
                        "значение — цена не изменится."
                    )
                result.unchanged += 1
                continue
            result.errors.append(
                PriceRowError(
                    row_number,
                    row.sku,
                    "формула цены не рассчитана — откройте файл в Excel, "
                    "нажмите F9 и сохраните",
                )
            )
            continue

        try:
            new_price, was_rounded = parse_price_details(
                row.price,
                round_extra_decimals=row.price_formula,
            )
        except ValueError as exc:
            result.errors.append(
                PriceRowError(row_number, row.sku, f"некорректная цена: {exc}")
            )
            continue

        if was_rounded:
            result.rounded += 1
        if new_price is None:
            result.unchanged += 1
            continue
        if product.price == new_price:
            result.unchanged += 1
            continue

        result.changes.append(
            PriceChange(
                row=row_number,
                sku=row.sku,
                name=product.name,
                old_price=product.price,
                new_price=new_price,
                was_rounded=was_rounded,
            )
        )

    if result.rounded:
        result.warnings.append(
            "Результаты формул округлены до 2 знаков после запятой: "
            f"{result.rounded} строк."
        )

    missing = sorted(set(db_products) - set(seen))
    result.missing_products = missing
    if missing:
        result.warnings.append(
            f"В файле отсутствует {len(missing)} товаров категории — "
            "их цены останутся без изменений."
        )
    return result


def parse_price_workbook(uploaded: Any, category: Category) -> PriceImportResult:
    """
    Проверяет xlsx и возвращает изменения/ошибки. В базу ничего не пишет.

    :raises PriceImportError: если файл целиком не подходит.
    """
    _ensure_fixed_prices(category)
    data = _read_upload(uploaded)
    raw_rows, header = _read_raw_rows(data)
    return _build_result(
        category,
        raw_rows,
        header,
        filename=getattr(uploaded, "name", "") or "",
    )


# ---------------------------------------------------------------------------
# Предпросмотр в сессии
# ---------------------------------------------------------------------------
def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def store_pending(
    session,
    category_id: int,
    changes: list[PriceChange],
    filename: str = "",
) -> str:
    """Кладёт изменения в сессию и возвращает одноразовый токен."""
    bucket = session.get(PENDING_SESSION_KEY)
    if not isinstance(bucket, dict):
        bucket = {}

    now = timezone.now()
    cutoff = now - PENDING_TTL
    for key, value in list(bucket.items()):
        created = _parse_datetime(value.get("created_at")) if isinstance(value, dict) else None
        if created is None or created < cutoff:
            bucket.pop(key, None)

    token = secrets.token_urlsafe(18)
    bucket[token] = {
        "category_id": category_id,
        "created_at": now.isoformat(),
        "filename": filename,
        "changes": {change.sku: str(change.new_price) for change in changes},
    }

    while len(bucket) > MAX_PENDING_IMPORTS:
        oldest = min(
            bucket,
            key=lambda key: _parse_datetime(bucket[key].get("created_at")) or now,
        )
        bucket.pop(oldest, None)

    session[PENDING_SESSION_KEY] = bucket
    return token


def drop_pending(session, token: str) -> None:
    bucket = session.get(PENDING_SESSION_KEY)
    if not isinstance(bucket, dict) or not token:
        return
    bucket.pop(token, None)
    if bucket:
        session[PENDING_SESSION_KEY] = bucket
    else:
        session.pop(PENDING_SESSION_KEY, None)


def load_pending(session, token: str, category_id: int) -> dict[str, Any] | None:
    """Возвращает проверенные изменения из сессии или None, если токен устарел."""
    bucket = session.get(PENDING_SESSION_KEY)
    if not isinstance(bucket, dict) or not token:
        return None

    item = bucket.get(token)
    if not isinstance(item, dict):
        return None
    if item.get("category_id") != category_id:
        return None

    created = _parse_datetime(item.get("created_at"))
    if created is None or timezone.now() - created > PENDING_TTL:
        drop_pending(session, token)
        return None

    raw_changes = item.get("changes")
    if not isinstance(raw_changes, dict) or not raw_changes:
        drop_pending(session, token)
        return None

    changes: dict[str, Decimal] = {}
    try:
        for sku, raw_price in raw_changes.items():
            price = parse_price(raw_price)
            if price is None:
                raise ValueError
            changes[str(sku)] = price
    except (TypeError, ValueError):
        drop_pending(session, token)
        return None

    return {
        "changes": changes,
        "filename": str(item.get("filename") or ""),
    }


# ---------------------------------------------------------------------------
# Применение
# ---------------------------------------------------------------------------
def apply_price_changes(
    category: Category,
    changes: Mapping[str, Decimal | str],
) -> list[Product]:
    """Атомарно обновляет цены. Возвращает изменённые товары."""
    if not changes:
        return []
    _ensure_fixed_prices(category)

    normalized: dict[str, Decimal] = {}
    for sku, value in changes.items():
        price = parse_price(value)
        if price is None:
            raise PriceImportError(f"Не указана цена для артикула {sku}.")
        normalized[str(sku)] = price

    with transaction.atomic():
        products = list(
            Product.objects.select_for_update().filter(
                category=category,
                sku__in=list(normalized),
            )
        )
        by_sku = {product.sku: product for product in products}
        missing = sorted(set(normalized) - set(by_sku))
        if missing:
            shown = ", ".join(missing[:10])
            if len(missing) > 10:
                shown += "…"
            raise PriceImportError(f"Не удалось найти товары: {shown}.")

        now = timezone.now()
        updated: list[Product] = []
        for sku, price in normalized.items():
            product = by_sku[sku]
            product.price = price
            product.updated_at = now
            updated.append(product)

        Product.objects.bulk_update(updated, ["price", "updated_at"], batch_size=500)

    return updated
