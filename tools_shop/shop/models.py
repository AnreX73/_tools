# pyright: reportGeneralTypeIssues=false, reportArgumentType=false, reportIncompatibleVariableOverride=false, reportIncompatibleMethodOverride=false, reportAttributeAccessIssue=false, reportOperatorIssue=false, reportIndexIssue=false, reportCallIssue=false
"""
shop/models.py

Концепция:
  * Category          — дерево (django-treebeard), товары лежат только в листьях.
  * Currency          — курс валюты для части категорий (base_price × курс × наценка).
  * Attribute         — справочник характеристик (клиент создаёт сам в админке).
  * AttributeOption   — варианты для характеристик типа «выбор».
  * CategoryAttribute — какие характеристики относятся к категории (наследуются вниз).
  * Product           — один артикул (SKU); значения характеристик в JSONB `attributes`,
                        ключ = Attribute.code.

Предполагается, что в shop/utils.py есть make_slug(text: str) -> str
(латиница, нижний регистр, слова через дефис).
"""
import re
import unicodedata
import uuid
from decimal import Decimal

from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from treebeard.mp_tree import MP_Node

from .utils import make_slug


# --------------------------------------------------------------------------
# Общие хелперы
# --------------------------------------------------------------------------
class SlugWithIdMixin(models.Model):
    """
    slug = make_slug(<slug_source_field>) + "-" + pk, например «frezy-kontsevye-17».
    pk известен только после INSERT, поэтому при создании сначала пишем временный
    уникальный slug, затем сразу обновляем (всё в одной транзакции).
    Slug не меняется при переименовании — чтобы не ломались ссылки.
    """
    slug = models.SlugField("Slug", max_length=255, unique=True, blank=True, editable=False)
    slug_source_field = "name"

    class Meta:
        abstract = True

    def build_slug(self):
        base = make_slug(getattr(self, self.slug_source_field) or "")
        # make_slug знает только кириллицу, а в названиях встречаются символы
        # вроде «Ø» (диаметр). URL-конвертер <slug:...> принимает только ASCII,
        # поэтому всё нелатинское из slug выкидываем.
        base = (unicodedata.normalize("NFKD", base)
                .encode("ascii", "ignore").decode("ascii"))
        base = re.sub(r"-+", "-", base)[:200].strip("-")
        return f"{base}-{self.pk}" if base else str(self.pk)

    def save(self, *args, **kwargs):
        if self.slug:
            return super().save(*args, **kwargs)
        with transaction.atomic():
            self.slug = uuid.uuid4().hex  # временный
            super().save(*args, **kwargs)
            self.slug = self.build_slug()
            type(self)._default_manager.filter(pk=self.pk).update(slug=self.slug)


def make_code(text, prefix):
    """Латинский код для JSON-ключа: «Диаметр» -> diametr; «40Х» -> o_40kh."""
    code = re.sub(r"[^a-z0-9]+", "_", make_slug(text)).strip("_")
    if not code or not code[0].isalpha():
        code = f"{prefix}_{code}".strip("_")
    return code[:60]


# --------------------------------------------------------------------------
# Валюта
# --------------------------------------------------------------------------
class Currency(models.Model):
    """Курс валюты, по которому считаются цены привязанных категорий."""

    code = models.CharField("Код", max_length=8, unique=True)
    name = models.CharField("Название", max_length=64)
    rate = models.DecimalField(
        "Курс, ₽ за единицу", max_digits=12, decimal_places=6,
        validators=[MinValueValidator(Decimal("0.000001"))],
        help_text="Например: 11.850000",
    )
    updated_at = models.DateTimeField("Изменён", auto_now=True)

    class Meta:
        verbose_name = "Валюта"
        verbose_name_plural = "Валюты"
        ordering = ["code"]

    def __str__(self):
        return f"{self.code} — {self.name}"


# --------------------------------------------------------------------------
# Дерево категорий
# --------------------------------------------------------------------------
class Category(SlugWithIdMixin, MP_Node):
    name = models.CharField("Название", max_length=255)
    description = models.TextField("Описание", blank=True)
    is_active = models.BooleanField("Показывать на сайте", default=True)
    currency = models.ForeignKey(
        Currency, null=True, blank=True, on_delete=models.PROTECT,
        related_name="categories", verbose_name="Валюта",
        help_text="Если выбрана, цена товаров считается по курсу",
    )
    markup_percent = models.DecimalField(
        "Наценка, %", max_digits=6, decimal_places=2, default=0,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Применяется только к валютным категориям",
    )

    # node_order_by НЕ задаём: порядок узлов клиент меняет перетаскиванием
    # в админке (treebeard.admin.TreeAdmin).

    class Meta:
        verbose_name = "Категория"
        verbose_name_plural = "Категории"

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.currency_id and self.numchild:
            raise ValidationError({
                "currency": "Привязка к валюте доступна только конечным категориям."
            })

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse("shop:category", args=[self.slug])

    # ---- обход дерева напрямую по path ------------------------------------
    # В treebeard 7 методы get_ancestors()/get_children() объявлены устаревшими
    # (удаление в 8-й версии), поэтому ходим по materialized path сами: формат
    # path — это склейка сегментов фиксированной длины steplen.
    def ancestor_ids(self):
        """pk всех предков, от корня к родителю."""
        if self.depth <= 1:
            return []
        prefixes = [self.path[:i] for i in range(self.steplen, len(self.path), self.steplen)]
        return list(type(self).objects.filter(path__in=prefixes).values_list("pk", flat=True))

    def path_ancestors(self):
        """Предки категории, упорядоченные от корня к родителю (для хлебных крошек)."""
        if self.depth <= 1:
            return type(self).objects.none()
        prefixes = [self.path[:i] for i in range(self.steplen, len(self.path), self.steplen)]
        return type(self).objects.filter(path__in=prefixes).order_by("path")

    def children_list(self):
        """Прямые потомки (активные), в порядке дерева."""
        return (type(self).objects
                .filter(path__startswith=self.path, depth=self.depth + 1, is_active=True)
                .order_by("path"))

    def leaf_descendant_ids(self):
        """pk всех конечных категорий в поддереве (включая саму себя, если она лист)."""
        if self.numchild == 0:
            return [self.pk]
        return list(
            type(self).objects
            .filter(path__startswith=self.path, numchild=0)
            .values_list("pk", flat=True)
        )

    def product_scope(self):
        """Товары в этой категории и во всех её подкатегориях."""
        return Product.objects.active().filter(category_id__in=self.leaf_descendant_ids())

    def get_attribute_schema(self):
        """
        {attribute.code: CategoryAttribute} для этой категории + всех предков.
        Если характеристика задана на нескольких уровнях, побеждает самый глубокий.
        """
        ancestor_ids = self.ancestor_ids()
        links = (
            CategoryAttribute.objects
            .filter(category_id__in=[*ancestor_ids, self.pk], attribute__is_active=True)
            .select_related("attribute", "category")
            .prefetch_related("attribute__options")
            .order_by("category__depth", "sort_order", "attribute__name")
        )
        schema = {}
        for link in links:  # от корня к листу -> более глубокий перезаписывает
            schema[link.attribute.code] = link
        return schema


# --------------------------------------------------------------------------
# Характеристики (то, что клиент добавляет сам)
# --------------------------------------------------------------------------
code_validator = RegexValidator(
    r"^[a-z][a-z0-9_]*$",
    "Только латиница в нижнем регистре, цифры и _, начинается с буквы.",
)


class Attribute(models.Model):
    class DataType(models.TextChoices):
        TEXT = "text", "Текст"
        INTEGER = "int", "Целое число"
        DECIMAL = "decimal", "Число (дробное)"
        BOOLEAN = "bool", "Да / Нет"
        CHOICE = "choice", "Выбор из списка (одно значение)"
        MULTI = "multi", "Выбор из списка (несколько значений)"

    name = models.CharField("Название", max_length=128)  # «Диаметр»
    code = models.CharField(
        "Код", max_length=64, unique=True, blank=True, validators=[code_validator],
        help_text="Ключ в JSON. Оставьте пустым — создастся автоматически. "
                  "После создания не меняется.",
    )
    data_type = models.CharField("Тип", max_length=16, choices=DataType.choices)
    unit = models.CharField("Ед. измерения", max_length=16, blank=True)  # мм, °, HRC
    is_active = models.BooleanField("Активна", default=True)

    class Meta:
        verbose_name = "Характеристика"
        verbose_name_plural = "Характеристики"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name}, {self.unit}" if self.unit else self.name

    @property
    def has_options(self):
        return self.data_type in (self.DataType.CHOICE, self.DataType.MULTI)

    def save(self, *args, **kwargs):
        if not self.code:
            base = make_code(self.name, "a")
            code, i = base, 2
            while Attribute.objects.filter(code=code).exists():
                code, i = f"{base}_{i}", i + 1
            self.code = code
        super().save(*args, **kwargs)


class AttributeOption(models.Model):
    attribute = models.ForeignKey(Attribute, on_delete=models.CASCADE, related_name="options")
    code = models.CharField("Код", max_length=64, blank=True, validators=[code_validator])
    label = models.CharField("Подпись", max_length=128)  # «Сталь», «Алюминий»
    sort_order = models.PositiveIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "Вариант значения"
        verbose_name_plural = "Варианты значений"
        ordering = ["sort_order", "label"]
        constraints = [
            models.UniqueConstraint(fields=["attribute", "code"], name="uniq_option_code_per_attr"),
        ]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        if not self.code:
            base = make_code(self.label, "o")
            code, i = base, 2
            siblings = AttributeOption.objects.filter(attribute_id=self.attribute_id)
            while siblings.filter(code=code).exists():
                code, i = f"{base}_{i}", i + 1
            self.code = code
        super().save(*args, **kwargs)


class CategoryAttribute(models.Model):
    """Привязка характеристики к категории. Действует и на все дочерние."""
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="attribute_links")
    attribute = models.ForeignKey(Attribute, on_delete=models.PROTECT, related_name="category_links")
    is_required = models.BooleanField("Обязательна", default=False)
    is_filterable = models.BooleanField("Показывать в фильтре", default=True)
    sort_order = models.PositiveIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "Характеристика категории"
        verbose_name_plural = "Характеристики категории"
        ordering = ["sort_order"]
        constraints = [
            models.UniqueConstraint(fields=["category", "attribute"], name="uniq_attr_per_category"),
        ]

    def __str__(self):
        return f"{self.category} → {self.attribute}"


# --------------------------------------------------------------------------
# Товар
# --------------------------------------------------------------------------
class Brand(models.Model):
    name = models.CharField("Бренд / производитель", max_length=128, unique=True)

    class Meta:
        verbose_name = "Бренд"
        verbose_name_plural = "Бренды"
        ordering = ["name"]

    def __str__(self):
        return self.name


class ProductQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def filter_by_attributes(self, equals=None, ranges=None):
        """
        equals: {"tool_material": "r6m5", "coated": True, "work_materials": ["steel", "alu"]}
            -> jsonb @> (использует GIN-индекс). Для списков — «содержит все».
        ranges: {"diameter": (6, 10)}  — (min, max), любой край может быть None.
        """
        qs = self
        for code, value in (equals or {}).items():
            qs = qs.filter(attributes__contains={code: value})
        for code, (low, high) in (ranges or {}).items():
            if low is not None:
                qs = qs.filter(**{f"attributes__{code}__gte": low})
            if high is not None:
                qs = qs.filter(**{f"attributes__{code}__lte": high})
        return qs


class Product(SlugWithIdMixin, models.Model):
    class Unit(models.TextChoices):
        PIECE = "шт", "шт"
        KG = "кг", "кг"
        LITER = "л", "л"
        KIT = "компл", "компл"
        PACK = "пач", "пач"

    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    brand = models.ForeignKey(Brand, null=True, blank=True, on_delete=models.PROTECT,
                              related_name="products")
    sku = models.CharField("Артикул", max_length=64, unique=True)
    name = models.CharField("Название", max_length=255)
    unit = models.CharField("Ед. измерения", max_length=16, choices=Unit.choices,
                            default=Unit.PIECE, blank=True)
    description = models.TextField("Описание", blank=True)
    # У активного товара всегда указана цена. Для скрытых товаров цена может быть пустой.
    price = models.DecimalField(
        "Цена", max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Обязательна для активного товара",
    )
    # Цена в валюте категории. Итоговая price считается по курсу и наценке.
    base_price = models.DecimalField(
        "Базовая цена в валюте", max_digits=12, decimal_places=4,
        null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Для валютных категорий: цена в валюте, из неё считается рублёвая",
    )
    is_active = models.BooleanField("Показывать на сайте", default=True)

    attributes = models.JSONField("Характеристики", default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        verbose_name = "Товар"
        verbose_name_plural = "Товары"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_active=False) | models.Q(price__isnull=False),
                name="active_product_requires_price",
            ),
        ]
        indexes = [
            models.Index(fields=["category", "is_active"], name="product_cat_active_idx"),
            GinIndex(fields=["attributes"], name="product_attrs_gin", opclasses=["jsonb_path_ops"]),
        ]

    def __str__(self):
        return f"{self.sku} — {self.name}"

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse("shop:product", args=[self.slug])

    @property
    def gallery_images(self):
        """Все изображения товара в порядке показа (учитывает prefetch)."""
        if hasattr(self, "prefetched_images"):
            return self.prefetched_images
        return self.images.all()

    @property
    def main_image(self):
        """Первое изображение товара, оптимизировано для prefetch."""
        # Если есть prefetch — берём из кэша, без запроса
        if hasattr(self, "prefetched_images"):
            first = self.prefetched_images[0] if self.prefetched_images else None
        else:
            # Fallback для мест, где prefetch не делался
            first = self.images.first()
        return first

    # ---- валидация и нормализация JSON по схеме категории ----
    def _apply_currency_price(self):
        """Пересчитывает рублёвую цену из базовой для валютной категории."""
        if self.base_price is None or self.category_id is None:
            return
        currency = self.category.currency
        if currency is None:
            return
        from .pricing import compute_price
        self.price = compute_price(
            self.base_price, currency.rate, self.category.markup_percent,
        )

    def clean(self):
        super().clean()
        if self.category_id is not None:
            if not self.category.is_leaf():
                raise ValidationError({
                    "category": "Товар можно положить только в конечную категорию."
                })
            try:
                self._apply_currency_price()
            except ValueError as exc:
                raise ValidationError({"base_price": str(exc)}) from exc
            if self.is_active and self.base_price is None and self.category.currency_id:
                raise ValidationError({
                    "base_price": (
                        "Для активного товара в валютной категории укажите "
                        "базовую цену."
                    )
                })
        if self.is_active and self.price is None:
            raise ValidationError({"price": "Для активного товара необходимо указать цену."})
        if self.category_id is None:
            return
        self.attributes = self.validate_attributes(self.attributes)

    def save(self, *args, **kwargs):
        try:
            self._apply_currency_price()
        except ValueError as exc:
            raise ValidationError({"base_price": str(exc)}) from exc
        super().save(*args, **kwargs)

    def validate_attributes(self, raw):
        """Возвращает очищенный dict или бросает ValidationError({'attributes': [...]})."""
        T = Attribute.DataType
        schema = self.category.get_attribute_schema()
        raw = {k: v for k, v in (raw or {}).items() if v not in (None, "", [])}
        errors, clean = [], {}

        unknown = set(raw) - set(schema)
        if unknown:
            errors.append(f"Характеристики не относятся к категории: {', '.join(sorted(unknown))}")

        for code, link in schema.items():
            attr = link.attribute
            if code not in raw:
                if link.is_required:
                    errors.append(f"«{attr.name}»: обязательное поле")
                continue
            value = raw[code]
            try:
                if attr.data_type == T.TEXT:
                    clean[code] = str(value).strip()
                elif attr.data_type == T.INTEGER:
                    if isinstance(value, bool) or int(value) != float(value):
                        raise ValueError
                    clean[code] = int(value)
                elif attr.data_type == T.DECIMAL:
                    if isinstance(value, bool):
                        raise ValueError
                    # float, а не Decimal: Decimal не сериализуется в JSON
                    clean[code] = float(str(value).replace(",", "."))
                elif attr.data_type == T.BOOLEAN:
                    if not isinstance(value, bool):
                        raise ValueError
                    clean[code] = value
                elif attr.data_type == T.CHOICE:
                    if value not in {o.code for o in attr.options.all()}:
                        raise ValueError
                    clean[code] = value
                elif attr.data_type == T.MULTI:
                    allowed = {o.code for o in attr.options.all()}
                    if not isinstance(value, list) or not set(value) <= allowed:
                        raise ValueError
                    clean[code] = sorted(set(value))
            except (ValueError, TypeError):
                errors.append(f"«{attr.name}»: недопустимое значение «{value}»")

        if errors:
            raise ValidationError({"attributes": errors})
        return clean


class ProductImage(models.Model):
    """Изображения товара. Первое по порядку = главное."""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField("Изображение", upload_to="products/%Y/%m/")
    sort_order = models.PositiveIntegerField("Порядок", default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Изображение товара"
        verbose_name_plural = "Изображения товара"
        ordering = ["sort_order", "id"]
        indexes = [
            models.Index(fields=["product", "sort_order"], name="product_image_order_idx"),
        ]

    def __str__(self):
        return f"{self.product.sku} — изображение {self.sort_order}"


class CategorySortRule(models.Model):
    """
    Одно правило сортировки выдачи для категории.
    Правила категории применяются по порядку sort_order (сверху вниз):
    «сначала по названию, потом по диаметру» = два правила.

    field — либо ключ встроенного поля ("name", "price" ...),
            либо "attr:<Attribute.code>" для характеристики из JSONB.
    Attribute.code после создания не меняется, поэтому хранить его строкой безопасно;
    если характеристику удалят/отключат — правило просто пропускается.
    """
    ATTR_PREFIX = "attr:"
    BUILTIN_LABELS = {
        "name": "Название",
        "sku": "Артикул",
        "price": "Цена",
        "brand": "Бренд",
        "created_at": "Дата добавления",
    }

    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="sort_rules")
    field = models.CharField("Сортировать по", max_length=80)
    descending = models.BooleanField("По убыванию", default=False)
    sort_order = models.PositiveIntegerField("Порядок", default=0, db_index=True)

    class Meta:
        verbose_name = "Правило сортировки"
        verbose_name_plural = "Правила сортировки выдачи"
        ordering = ["sort_order"]  # adminsortable2 берёт поле порядка отсюда

    def __str__(self):
        return f"{self.field} {'↓' if self.descending else '↑'}"


# --------------------------------------------------------------------------
# Справочники (PDF-каталоги)
# --------------------------------------------------------------------------
class Catalog(SlugWithIdMixin, models.Model):
    """
    PDF-справочник/каталог (например, каталог фрез конкретного бренда).
    Привязка к товарам, категориям и брендам — необязательная и независимая:
    один каталог может закрывать как отдельные товары, так и целую категорию
    или бренд целиком. На страницах товара показываем объединение всех трёх связей.
    """
    name = models.CharField("Название", max_length=255)
    description = models.TextField("Описание", blank=True)
    file = models.FileField(
        "PDF-файл", upload_to="catalogs/%Y/%m/",
        validators=[FileExtensionValidator(allowed_extensions=["pdf"])],
    )
    cover = models.ImageField("Обложка", upload_to="catalogs/covers/%Y/%m/", blank=True)

    products = models.ManyToManyField(Product, verbose_name="Товары", blank=True,
                                      related_name="catalogs")
    categories = models.ManyToManyField(Category, verbose_name="Категории", blank=True,
                                        related_name="catalogs")
    brands = models.ManyToManyField(Brand, verbose_name="Бренды", blank=True,
                                    related_name="catalogs")

    is_active = models.BooleanField("Показывать на сайте", default=True)
    sort_order = models.PositiveIntegerField("Порядок", default=0, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Справочник"
        verbose_name_plural = "Справочники"
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        """Отдельной страницы у каталога нет — ссылка ведёт прямо на PDF-файл."""
        return self.file.url


# --------------------------------------------------------------------------
# Всплывающее окно при входе на сайт
# --------------------------------------------------------------------------
class PopupNotice(models.Model):
    """
    Объявление, которое показывается посетителю при входе на сайт.
    Активным может быть только одно окно за раз (см. UniqueConstraint).
    Показ — один раз за сессию браузера, логика на клиенте (static/js/popup.js).
    """
    title = models.CharField("Заголовок", max_length=255, blank=True)
    text = models.TextField("Текст", blank=True)
    image = models.ImageField("Картинка", upload_to="popups/%Y/%m/", blank=True)
    button_text = models.CharField("Подпись кнопки", max_length=64, blank=True)
    button_url = models.CharField(
        "Ссылка кнопки", max_length=500, blank=True,
        help_text="Внутренний путь (/catalog/) или полный URL. Пусто — кнопка просто закрывает окно.",
    )
    is_active = models.BooleanField("Показывать на сайте", default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Всплывающее окно"
        verbose_name_plural = "Всплывающие окна"
        ordering = ["-updated_at"]
        # На уровне БД: не больше одной строки с is_active=True.
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="single_active_popup",
            ),
        ]

    def __str__(self):
        return self.title or f"Всплывающее окно #{self.pk}"

    @property
    def is_empty(self):
        """Полностью пустое окно показывать не нужно."""
        return not (self.title or self.text or self.has_image)

    @property
    def has_image(self):
        """Есть ли файл картинки в хранилище (путь в БД мог остаться без файла)."""
        if not self.image:
            return False
        try:
            return self.image.storage.exists(self.image.name)
        except OSError:
            return False

    @classmethod
    def deactivate_others(cls, keep_pk=None):
        """Снимает флаг «Показывать на сайте» со всех окон, кроме указанного."""
        qs = cls.objects.filter(is_active=True)
        if keep_pk:
            qs = qs.exclude(pk=keep_pk)
        return qs.update(is_active=False)

    def save(self, *args, **kwargs):
        # Активным может быть только одно окно: гасим остальные в одной транзакции
        # (та же гарантия дублируется partial-unique-индексом single_active_popup).
        with transaction.atomic():
            if self.is_active:
                type(self).deactivate_others(self.pk)
            super().save(*args, **kwargs)

    @classmethod
    def get_active(cls):
        """Активное окно или None. Одно за раз, пустое не берём."""
        return (cls.objects.filter(is_active=True)
                .exclude(title="", text="", image="")  # все три пустые
                .first())



class Info(models.Model):
    """
    Информационная или юридическая страница: оферта, политика ПД и т.п.

    Текст хранится в разделах ``InfoSection``, а не в одном HTML-поле: так его
    можно править в админке без знания разметки. Реквизиты продавца
    подставляются токенами при выводе (см. ``shop/info.py``).
    """

    class Kind(models.TextChoices):
        OFFER = "offer", "Публичная оферта"
        PRIVACY = "privacy", "Политика обработки персональных данных"
        TERMS = "terms", "Пользовательское соглашение"
        CONSENT = "consent", "Согласие на обработку персональных данных"
        DELIVERY = "delivery", "Доставка и оплата"
        RETURNS = "returns", "Возврат и гарантия"
        ABOUT = "about", "О компании"
        OTHER = "other", "Прочее"

    #: Страницы, на которые ссылаются оформление заказа и страница «Правовая
    #: информация». Их слаг нельзя менять, а страницу — снимать с публикации.
    LEGACY_SLUGS = frozenset({"offer", "privacy"})

    kind = models.CharField(
        "Тип страницы",
        max_length=20,
        choices=Kind.choices,
        default=Kind.OTHER,
    )
    title = models.CharField("Заголовок", max_length=200)
    slug = models.SlugField(
        "Слаг",
        max_length=60,
        unique=True,
        blank=True,
        help_text="Цифры, латиница, дефисы. Пусто — сгенерируется из заголовка.",
    )
    notice = models.TextField(
        "Предупреждение",
        blank=True,
        help_text="Необязательный блок в начале страницы, например «Текст в разработке».",
    )
    revision_date = models.DateField("Дата редакции", default=timezone.localdate)
    image = models.ImageField("Изображение", upload_to="info/", blank=True)
    is_active = models.BooleanField("Отображать на сайте", default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = make_slug(self.title or "info")
            base = (unicodedata.normalize("NFKD", base)
                    .encode("ascii", "ignore").decode("ascii"))
            base = re.sub(r"-+", "-", base)[:50].strip("-") or "info"
            slug, number = base, 2
            while type(self).objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{number}"
                number += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        if self.slug in self.LEGACY_SLUGS:
            return f"{reverse('shop:legal')}?tab={self.slug}"
        return reverse("shop:info", kwargs={"slug": self.slug})

    class Meta:
        verbose_name = "Информационная страница"
        verbose_name_plural = "Информационные страницы"
        ordering = ["kind", "title"]


class InfoSection(models.Model):
    """Раздел информационной страницы: необязательный заголовок и текст."""

    info = models.ForeignKey(
        Info,
        verbose_name="Страница",
        related_name="sections",
        on_delete=models.CASCADE,
    )
    heading = models.CharField("Заголовок раздела", max_length=200, blank=True)
    body = models.TextField(
        "Текст",
        blank=True,
        help_text=(
            "Пустая строка — новый абзац, «- » — маркированный список, "
            "«1. » — нумерованный. Токены вроде [[ИНН]] подставляются автоматически."
        ),
    )
    sort_order = models.PositiveIntegerField("Порядок", default=0, db_index=True)

    class Meta:
        verbose_name = "Раздел"
        verbose_name_plural = "Разделы"
        ordering = ["sort_order", "id"]  # adminsortable2 берёт поле порядка отсюда

    def __str__(self):
        return self.heading or f"Раздел #{self.pk}"
