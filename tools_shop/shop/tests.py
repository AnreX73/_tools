"""
Тесты каталога: дерево, характеристики, фильтры и slug.

Запуск (нужен PostgreSQL):
    python manage.py test shop
"""
# Django's dynamic ORM and test-client APIs are not fully represented by the
# project's pyright stubs.
# pyright: reportAttributeAccessIssue=false, reportGeneralTypeIssues=false
import re
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from zipfile import ZIP_DEFLATED, ZipFile

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from companies.models import SellerProfile

from . import catalog
from .models import (
    Attribute, AttributeOption, Category, CategoryAttribute, Currency, Info, InfoSection,
    PopupNotice, Product, ProductImage,
)
from .price_batch import (
    EXPORT_HEADERS,
    PriceImportError,
    build_price_workbook,
    parse_price,
)
from .pricing import (
    apply_fill_base_prices,
    apply_recalc,
    compute_price,
    derive_base_price,
    preview_fill_base_prices,
    preview_recalc,
    recalculate_category,
)

T = Attribute.DataType


class CatalogTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = Category.objects.add_root(
            create_kwargs={"name": "Металлорежущий инструмент"}
        )
        cls.leaf = Category.objects.add_child(cls.root, create_kwargs={"name": "Свёрла"})

        cls.material = Attribute.objects.create(
            name="Материал инструмента", code="tool_material", data_type=T.CHOICE
        )
        AttributeOption.objects.create(attribute=cls.material, code="r6m5", label="Р6М5")
        AttributeOption.objects.create(attribute=cls.material, code="carbide", label="Твёрдый сплав")

        cls.work = Attribute.objects.create(
            name="Обрабатываемый материал", code="work_materials", data_type=T.MULTI
        )
        AttributeOption.objects.create(attribute=cls.work, code="steel", label="Сталь")
        AttributeOption.objects.create(attribute=cls.work, code="aluminium", label="Алюминий")

        cls.diameter = Attribute.objects.create(
            name="Диаметр", code="diameter", data_type=T.DECIMAL, unit="мм"
        )

        # общие характеристики — на корне, диаметр — на листе
        CategoryAttribute.objects.create(category=cls.root, attribute=cls.material, is_filterable=True)
        CategoryAttribute.objects.create(category=cls.root, attribute=cls.work, is_filterable=True)
        CategoryAttribute.objects.create(category=cls.leaf, attribute=cls.diameter, is_filterable=True)

        cls.p1 = cls._product("DR-001", "Сверло Ø6,0 мм", {"tool_material": "r6m5",
                                                          "work_materials": ["steel"],
                                                          "diameter": 6.0})
        cls.p2 = cls._product("DR-002", "Сверло Ø8,0 мм", {"tool_material": "r6m5",
                                                          "work_materials": ["steel", "aluminium"],
                                                          "diameter": 8.0})
        cls.p3 = cls._product("DR-003", "Сверло Ø12,0 мм", {"tool_material": "carbide",
                                                            "work_materials": ["aluminium"],
                                                            "diameter": 12.0})

    @classmethod
    def _product(cls, sku, name, attributes):
        product = Product(sku=sku, name=name, category=cls.leaf, price=100, attributes=attributes)
        product.full_clean()
        product.save()
        return product

    # ---- цена ----
    def test_active_product_requires_price(self):
        product = Product(
            sku="NO-PRICE", name="Товар без цены", category=self.leaf,
            is_active=True, attributes={},
        )
        with self.assertRaises(ValidationError):
            product.full_clean()

    def test_inactive_product_may_have_no_price(self):
        product = Product(
            sku="HIDDEN", name="Скрытый товар", category=self.leaf,
            is_active=False, attributes={},
        )
        product.full_clean()

    # ---- slug ----
    def test_slug_is_ascii_for_diameter_symbol(self):
        self.assertTrue(self.p1.slug.isascii(), self.p1.slug)
        self.assertNotIn("ø", self.p1.slug.lower())
        # и URL реально резолвится
        self.assertTrue(self.p1.get_absolute_url().startswith("/product/"))

    # ---- дерево ----
    def test_schema_is_inherited_from_ancestors(self):
        schema = self.leaf.get_attribute_schema()
        self.assertEqual(set(schema), {"tool_material", "work_materials", "diameter"})

    def test_root_scope_includes_leaf_products(self):
        self.assertEqual(self.root.product_scope().count(), 3)

    # ---- страницы ----
    def test_category_page_and_htmx_partial(self):
        url = self.leaf.get_absolute_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="catalog-body"')

        partial = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(partial.status_code, 200)
        self.assertNotContains(partial, "<html")
        self.assertContains(partial, 'id="catalog-body"')

    def test_product_page(self):
        response = self.client.get(self.p1.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Материал инструмента")

    # ---- галерея изображений ----
    def test_product_gallery_shows_all_images(self):
        for number in range(3):
            ProductImage.objects.create(
                product=self.p1, image=f"products/test{number}.png", sort_order=number
            )

        page = self.client.get(self.p1.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        for number in range(3):
            self.assertContains(page, f"products/test{number}.png")
        self.assertContains(page, "data-slider-next")
        self.assertContains(page, "1 / 3")

        card = self.client.get(f"/product/{self.p1.slug}/card/")
        self.assertEqual(card.status_code, 200)
        for number in range(3):
            self.assertContains(card, f"products/test{number}.png")
        self.assertContains(card, "data-slider-next")
        self.assertContains(card, "1 / 3")

    def test_product_gallery_single_image_has_no_navigation(self):
        ProductImage.objects.create(product=self.p2, image="products/single.png")

        page = self.client.get(self.p2.get_absolute_url())
        self.assertContains(page, "products/single.png")
        self.assertNotContains(page, "data-slider-next")
        self.assertNotContains(page, "data-slider-counter")

    # ---- фильтры ----
    def _ids(self, response):
        return {p["product"].pk for p in response.context["products"]}

    def test_choice_filter(self):
        response = self.client.get(self.leaf.get_absolute_url(), {"a__tool_material": "r6m5"})
        self.assertEqual(self._ids(response), {self.p1.pk, self.p2.pk})

    def test_multi_filter_is_or_within_attribute(self):
        base = self.leaf.get_absolute_url()
        self.assertEqual(
            self._ids(self.client.get(base, {"a__work_materials": "steel"})),
            {self.p1.pk, self.p2.pk},
        )
        self.assertEqual(
            self._ids(self.client.get(base, {"a__work_materials": ["steel", "aluminium"]})),
            {self.p1.pk, self.p2.pk, self.p3.pk},
        )

    def test_range_filter(self):
        response = self.client.get(
            self.leaf.get_absolute_url(), {"a__diameter__min": "7", "a__diameter__max": "10"}
        )
        self.assertEqual(self._ids(response), {self.p2.pk})

    def test_unknown_filter_value_is_ignored(self):
        response = self.client.get(self.leaf.get_absolute_url(), {"a__tool_material": "nope"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._ids(response), {self.p1.pk, self.p2.pk, self.p3.pk})

    # ---- фасеты ----
    def _facet(self, facets, code):
        return next(f for f in facets if f["code"] == code)

    def test_facet_counts_exclude_own_filter(self):
        schema = self.leaf.get_attribute_schema()
        state = catalog.parse_filters(QueryDict("a__work_materials=steel"), schema)
        facets = catalog.build_facets(self.leaf.product_scope(), schema, state)

        work = self._facet(facets, "work_materials")
        counts = {o["code"]: o["count"] for o in work["options"]}
        # выбран steel, но счётчики остальных значений не обнуляются
        self.assertEqual(counts, {"steel": 2, "aluminium": 2})

        material = self._facet(facets, "tool_material")
        counts = {o["code"]: o["count"] for o in material["options"]}
        self.assertEqual(counts, {"r6m5": 2, "carbide": 0})

    def test_range_facet_bounds(self):
        schema = self.leaf.get_attribute_schema()
        facets = catalog.build_facets(self.leaf.product_scope(), schema, catalog.FilterState())
        diameter = self._facet(facets, "diameter")
        self.assertEqual((diameter["min"], diameter["max"]), (6, 12))

    # ---- админская форма характеристик ----
    def test_admin_attributes_fields_endpoint(self):
        user = get_user_model().objects.create_superuser(username="admin", password="test-only")  # noqa: S106
        self.client.force_login(user)
        response = self.client.get(
            "/admin/shop/product/attributes-fields/", {"category": self.leaf.pk}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "attributes__diameter")
        self.assertContains(response, "attributes__tool_material")

    # ---- десктоп: каскадная навигация и инлайн-карточка товара ----
    def test_category_page_passes_cascade_path(self):
        response = self.client.get(self.leaf.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["cascade_path"], [self.root.slug, self.leaf.slug])
        self.assertIn(self.root, list(response.context["root_categories"]))
        self.assertContains(response, 'id="cascade-columns"')

        # htmx-загрузка не затронута — отдаёт тот же мобильный партиал, без cascade_path
        partial = self.client.get(self.leaf.get_absolute_url(), HTTP_HX_REQUEST="true")
        self.assertNotIn("cascade_path", partial.context)

    def test_cascade_root_endpoint(self):
        response = self.client.get("/cascade/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<html")
        self.assertContains(response, self.root.name)
        self.assertContains(response, f'hx-get="/cascade/{self.root.slug}/"')

    def test_cascade_level_non_leaf_returns_children(self):
        response = self.client.get(f"/cascade/{self.root.slug}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'id="cascade-col-{self.root.depth}"')
        self.assertContains(response, self.leaf.name)

    def test_cascade_toggle_closes_on_repeat_click_is_pure_client_state(self):
        # Сервер не знает про раскрыто/свёрнуто — проверяем, что каждая кнопка
        # узла в ответе уникальна (нет дублирующего узла с тем же hx-get в ответе),
        # иначе cascadeNav.toggle на клиенте не сможет надёжно отследить is-active.
        response = self.client.get(f"/cascade/{self.root.slug}/")
        self.assertEqual(
            response.content.decode().count(f'hx-get="/cascade/{self.leaf.slug}/"'), 1
        )

    def test_cascade_level_leaf_returns_products(self):
        response = self.client.get(f"/cascade/{self.leaf.slug}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'id="cascade-col-{self.leaf.depth}"')
        self.assertContains(response, self.p1.sku)
        self.assertContains(response, self.p2.sku)
        self.assertContains(response, self.p3.sku)

    def test_product_card_endpoint(self):
        response = self.client.get(f"/product/{self.p1.slug}/card/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<html")
        self.assertContains(response, "В корзину")
        self.assertContains(response, self.p1.get_absolute_url())

    def test_index_page_has_desktop_rail_and_mobile_tiles(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="cascade-columns"')
        self.assertContains(response, 'class="cascade-rail"')
        self.assertContains(response, 'class="hero"')
        self.assertContains(response, self.root.name)


class SearchTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import Brand

        cls.root = Category.objects.add_root(create_kwargs={"name": "Металлорежущий инструмент"})
        cls.leaf = Category.objects.add_child(cls.root, create_kwargs={"name": "Свёрла по металлу"})
        cls.other = Category.objects.add_child(cls.root, create_kwargs={"name": "Фрезы"})
        brand = Brand.objects.create(name="Bosch")

        def make(sku, name, category, **extra):
            return Product.objects.create(sku=sku, name=name, category=category, **extra)

        cls.drill6 = make("DR-001", "Сверло спиральное Ø6,0 мм", cls.leaf, brand=brand, price=120)
        cls.drill8 = make("DR-002", "Сверло спиральное Ø8,0 мм", cls.leaf, price=180)
        cls.mill = make("ML-100", "Фреза концевая твёрдосплавная", cls.other, price=950)
        cls.hidden = make("DR-999", "Сверло скрытое", cls.leaf, is_active=False)

    def _ids(self, query):
        from . import search
        return [p.pk for p in search.search_products(query)]

    def test_all_words_required_any_order_and_case(self):
        self.assertEqual(self._ids("6,0 СВЕРЛО"), [self.drill6.pk])
        self.assertEqual(set(self._ids("сверло")), {self.drill6.pk, self.drill8.pk})

    def test_decimal_comma_equals_dot(self):
        self.assertEqual(self._ids("сверло 6.0"), [self.drill6.pk])
        self.assertEqual(self._ids("сверло 6,0"), [self.drill6.pk])

    def test_yo_is_e(self):
        self.assertEqual(self._ids("твердосплавная"), [self.mill.pk])
        self.assertEqual(self._ids("твёрдосплавная"), [self.mill.pk])

    def test_sku_without_separators_and_ranking(self):
        self.assertEqual(self._ids("dr001"), [self.drill6.pk])
        # точное совпадение артикула — первым
        self.assertEqual(self._ids("DR-002")[0], self.drill8.pk)

    def test_brand_and_inactive(self):
        self.assertEqual(self._ids("bosch"), [self.drill6.pk])
        self.assertNotIn(self.hidden.pk, self._ids("скрытое"))

    def test_short_query_returns_nothing(self):
        self.assertEqual(self._ids("с"), [])

    def test_like_wildcards_are_literal(self):
        self.assertEqual(self._ids("%%"), [])
        self.assertEqual(self._ids("__"), [])

    def test_categories(self):
        from . import search
        self.assertEqual(search.search_categories("сверла"), [self.leaf])

    def test_suggest_endpoint(self):
        response = self.client.get("/search/suggest/", {"q": "сверло"}, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<html")
        self.assertContains(response, "<mark>Сверло</mark>", count=2)
        self.assertContains(response, "/search/?q=%D1%81%D0%B2%D0%B5%D1%80%D0%BB%D0%BE")

        empty = self.client.get("/search/suggest/", {"q": "х"})
        self.assertEqual(empty.content.strip(), b"")

        nothing = self.client.get("/search/suggest/", {"q": "несуществующее"})
        self.assertContains(nothing, "Ничего не нашлось")

    def test_highlight_escapes_html(self):
        from .templatetags.shop_search import highlight
        self.assertEqual(highlight("<b>Сверло</b>", "сверло"), "&lt;b&gt;<mark>Сверло</mark>&lt;/b&gt;")
        self.assertEqual(highlight("Твёрдый", "твердый"), "<mark>Твёрдый</mark>")
        self.assertEqual(highlight("Ø0.20 мм", "0,20"), "Ø<mark>0.20</mark> мм")

    def test_results_page(self):
        response = self.client.get("/search/", {"q": "сверло"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total"], 2)
        self.assertContains(response, 'value="сверло"')
        self.assertContains(response, "Свёрла по металлу")  # категория на карточке

        for q in ("", "с"):
            self.assertEqual(self.client.get("/search/", {"q": q}).status_code, 200)

    def test_results_page_breadcrumb_for_desktop_rows(self):
        response = self.client.get("/search/", {"q": "сверло"})
        breadcrumb_map = {
            item["product"].pk: item["breadcrumb"] for item in response.context["products"]
        }
        self.assertEqual(
            breadcrumb_map[self.drill6.pk],
            [self.root.name, self.leaf.name],
        )
        self.assertContains(response, "Металлорежущий инструмент → Свёрла по металлу")


class PopupNoticeTestCase(TestCase):
    """Всплывающее окно при входе на сайт."""

    def test_get_active_returns_active_and_none_when_inactive(self):
        self.assertIsNone(PopupNotice.get_active())
        popup = PopupNotice.objects.create(title="Акция", is_active=True)
        self.assertEqual(PopupNotice.get_active(), popup)

        popup.is_active = False
        popup.save()
        self.assertIsNone(PopupNotice.get_active())

    def test_only_one_active_row_is_kept_by_save(self):
        first = PopupNotice.objects.create(title="Первое", is_active=True)
        second = PopupNotice.objects.create(title="Второе", is_active=True)
        first.refresh_from_db()
        self.assertFalse(first.is_active)
        self.assertEqual(PopupNotice.objects.filter(is_active=True).get(), second)

    def test_db_constraint_blocks_two_active_rows(self):
        PopupNotice.objects.create(title="Первое", is_active=True)
        second = PopupNotice.objects.create(title="Второе", is_active=False)
        # bulk update обходит save() — ограничение ловит уже сама БД
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PopupNotice.objects.filter(pk=second.pk).update(is_active=True)

    def test_empty_active_popup_is_not_shown(self):
        PopupNotice.objects.create(is_active=True)  # все содержательные поля пусты
        self.assertIsNone(PopupNotice.get_active())

    def test_popup_rendered_on_site_only_when_active(self):
        self.assertNotContains(self.client.get("/"), 'id="site-popup"')

        popup = PopupNotice.objects.create(
            title="Скидки", text="Скидки на свёрла", button_text="В каталог",
            button_url="/catalog/", is_active=True,
        )
        response = self.client.get("/")
        self.assertContains(response, 'id="site-popup"')
        self.assertContains(response, "Скидки на свёрла")
        self.assertContains(response, f'data-popup-id="{popup.pk}"')
        self.assertContains(response, 'href="/catalog/"')

    def test_missing_popup_image_file_is_not_rendered(self):
        popup = PopupNotice.objects.create(
            title="Акция", image="popups/2026/10/missing.png", is_active=True,
        )
        response = self.client.get("/")
        self.assertContains(response, f'data-popup-id="{popup.pk}"')
        self.assertNotContains(response, "missing.png")

    def test_admin_deactivates_previous_active_popup(self):
        first = PopupNotice.objects.create(title="Первое", is_active=True)
        user = get_user_model().objects.create_superuser(
            username="popup-admin", password="test-only",  # noqa: S106
        )
        self.client.force_login(user)
        response = self.client.post(
            "/admin/shop/popupnotice/add/",
            {"title": "Второе", "text": "", "button_text": "", "button_url": "", "is_active": "on"},
        )
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        self.assertFalse(first.is_active)
        self.assertEqual(PopupNotice.objects.filter(is_active=True).count(), 1)


class RaisePricesCommandTestCase(TestCase):
    """Команда raise_prices: наценка процентом и заглушка с единой ценой."""

    @classmethod
    def setUpTestData(cls):
        root = Category.objects.add_root(create_kwargs={"name": "Инструмент"})
        cls.leaf = Category.objects.add_child(root, create_kwargs={"name": "Свёрла"})
        cls.cheap = cls._product("RP-100", 100)
        cls.rounds = cls._product("RP-4098", 4098)
        cls.hidden = cls._product("RP-300", 300, is_active=False)
        cls.zero = cls._product("RP-0", 0, is_active=False)
        cls.no_price = cls._product("RP-NONE", None, is_active=False)

    @classmethod
    def _product(cls, sku, price, is_active=True):
        return Product.objects.create(
            sku=sku, name=f"Товар {sku}", category=cls.leaf,
            price=price, is_active=is_active, attributes={},
        )

    def _run(self, *args):
        out = StringIO()
        call_command("raise_prices", *args, stdout=out)
        return out.getvalue()

    def _prices(self):
        return dict(Product.objects.values_list("sku", "price"))

    # ---- режим процентов ----
    def test_default_percent_raises_prices_by_15(self):
        self._run()
        prices = self._prices()
        self.assertEqual(prices["RP-100"], Decimal("115.00"))
        # 4098 * 1.15 = 4712.7 — копейки сохраняются
        self.assertEqual(prices["RP-4098"], Decimal("4712.70"))
        self.assertEqual(prices["RP-300"], Decimal("345.00"))    # скрытый товар тоже
        self.assertEqual(prices["RP-0"], Decimal("0.00"))
        self.assertIsNone(prices["RP-NONE"])

    def test_percent_is_configurable(self):
        self._run("--percent", "10")
        self.assertEqual(self._prices()["RP-100"], Decimal("110.00"))

    def test_dry_run_changes_nothing(self):
        output = self._run("--dry-run")
        self.assertIn("Dry-run", output)
        self.assertEqual(self._prices()["RP-100"], Decimal("100.00"))
        self.assertEqual(self._prices()["RP-4098"], Decimal("4098.00"))

    def test_updated_at_is_touched(self):
        before = Product.objects.get(sku="RP-100").updated_at
        self._run()
        self.assertGreater(Product.objects.get(sku="RP-100").updated_at, before)

    # ---- заглушка с единой ценой ----
    def test_fixed_price_requires_yes(self):
        output = self._run("--fixed-price", "777")
        self.assertIn("--yes", output)
        self.assertEqual(self._prices()["RP-100"], Decimal("100.00"))
        self.assertEqual(self._prices()["RP-4098"], Decimal("4098.00"))

    def test_fixed_price_sets_same_price_for_all_priced_products(self):
        self._run("--fixed-price", "777", "--yes")
        prices = self._prices()
        self.assertEqual(prices["RP-100"], Decimal("777.00"))
        self.assertEqual(prices["RP-4098"], Decimal("777.00"))
        self.assertEqual(prices["RP-300"], Decimal("777.00"))
        # без цены и с ценой 0 остаются нетронутыми
        self.assertEqual(prices["RP-0"], Decimal("0.00"))
        self.assertIsNone(prices["RP-NONE"])

    def test_fixed_price_dry_run_does_not_write(self):
        self._run("--fixed-price", "777", "--dry-run")
        self.assertEqual(self._prices()["RP-100"], Decimal("100.00"))

    def test_negative_fixed_price_is_rejected(self):
        with self.assertRaises(CommandError):
            self._run("--fixed-price", "-1", "--yes")

    # ---- взаимоисключающие режимы ----
    def test_percent_and_fixed_price_together_is_an_error(self):
        with self.assertRaises(CommandError):
            self._run("--percent", "10", "--fixed-price", "777")


class ReplaceInNamesCommandTestCase(TestCase):
    """Команда replace_in_names: замена слова в названиях товаров."""

    @classmethod
    def setUpTestData(cls):
        root = Category.objects.add_root(create_kwargs={"name": "Инструмент"})
        cls.leaf = Category.objects.add_child(root, create_kwargs={"name": "Свёрла"})
        cls.trailing = cls._product("RIN-1", "Втулка переходная D20-06 Fenwerk")
        cls.glued = cls._product("RIN-2", "Метчик машинный M3x0.5 DIN371Fenwerk")
        cls.comma = cls._product("RIN-3", "Сверло HSSE N15C-0990 Fenwerk, шт")
        cls.only = cls._product("RIN-4", "Fenwerk")
        cls.other = cls._product("RIN-5", "Фреза без лишних слов")

    @classmethod
    def _product(cls, sku, name):
        return Product.objects.create(
            sku=sku, name=name, category=cls.leaf,
            price=100, is_active=True, attributes={},
        )

    def _run(self, *args):
        out = StringIO()
        call_command("replace_in_names", *args, stdout=out)
        return out.getvalue()

    def _names(self):
        return dict(Product.objects.values_list("sku", "name"))

    # ---- удаление слова ----
    def test_removes_trailing_word(self):
        self._run("--find", "Fenwerk", "--replace", "")
        names = self._names()
        self.assertEqual(names["RIN-1"], "Втулка переходная D20-06")
        self.assertEqual(names["RIN-5"], "Фреза без лишних слов")  # не задет

    def test_removes_word_glued_to_previous(self):
        self._run("--find", "Fenwerk", "--replace", "")
        self.assertEqual(self._names()["RIN-2"], "Метчик машинный M3x0.5 DIN371")

    def test_cleans_space_before_comma(self):
        self._run("--find", "Fenwerk", "--replace", "")
        self.assertEqual(self._names()["RIN-3"], "Сверло HSSE N15C-0990, шт")

    def test_empty_result_is_skipped_and_reported(self):
        output = self._run("--find", "Fenwerk", "--replace", "")
        self.assertIn("Пропущено", output)
        self.assertEqual(self._names()["RIN-4"], "Fenwerk")

    # ---- замена слова, а не только удаление ----
    def test_replaces_word_with_another(self):
        self._run("--find", "Fenwerk", "--replace", "Прогресс")
        self.assertEqual(self._names()["RIN-1"], "Втулка переходная D20-06 Прогресс")

    # ---- режимы и защита ----
    def test_dry_run_changes_nothing(self):
        output = self._run("--find", "Fenwerk", "--replace", "", "--dry-run")
        self.assertIn("Dry-run", output)
        self.assertEqual(self._names()["RIN-1"], "Втулка переходная D20-06 Fenwerk")

    def test_empty_find_is_an_error(self):
        with self.assertRaises(CommandError):
            self._run("--find", "", "--replace", "x")

    def test_same_find_and_replace_is_an_error(self):
        with self.assertRaises(CommandError):
            self._run("--find", "Fenwerk", "--replace", "Fenwerk")

    # ---- slug и updated_at ----
    def test_slug_is_untouched_by_default(self):
        before = Product.objects.get(sku="RIN-1").slug
        self._run("--find", "Fenwerk", "--replace", "")
        self.assertEqual(Product.objects.get(sku="RIN-1").slug, before)

    def test_rebuild_slugs_updates_slug_of_changed_products(self):
        self._run("--find", "Fenwerk", "--replace", "", "--rebuild-slugs")
        self.assertNotIn("fenwerk", Product.objects.get(sku="RIN-1").slug)

    def test_updated_at_is_touched(self):
        before = Product.objects.get(sku="RIN-1").updated_at
        self._run("--find", "Fenwerk", "--replace", "")
        self.assertGreater(Product.objects.get(sku="RIN-1").updated_at, before)


class InfoPageTestCase(TestCase):
    """Информационные и юридические страницы из админки."""

    @classmethod
    def setUpTestData(cls):
        cls.page = Info.objects.create(
            kind=Info.Kind.TERMS,
            title="Пользовательское соглашение",
            slug="terms-test",
            notice="Черновик документа.",
            revision_date=date(2026, 10, 28),
        )
        InfoSection.objects.create(
            info=cls.page,
            heading="1. Общие условия",
            body=(
                "Первое условие.\n\n"
                "- пункт один\n"
                "- пункт два\n\n"
                "ИНН: [[ИНН]]."
            ),
            sort_order=1,
        )
        InfoSection.objects.create(
            info=cls.page,
            heading="2. Реквизиты",
            body="[[РЕКВИЗИТЫ]]",
            sort_order=2,
        )

    def _get_page(self):
        return self.client.get(reverse("shop:info", kwargs={"slug": self.page.slug}))

    def test_renders_sections_in_order(self):
        response = self._get_page()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Пользовательское соглашение")
        self.assertContains(response, "Редакция от 28.10.2026")
        self.assertContains(response, "Черновик документа.")
        self.assertLess(
            response.content.index("1. Общие условия".encode()),
            response.content.index("2. Реквизиты".encode()),
        )
        self.assertContains(response, "<li>пункт один</li>")

    def test_seller_tokens_and_requisites(self):
        SellerProfile.objects.create(
            short_name="ООО «Тестовый продавец»",
            full_name="Общество с ограниченной ответственностью «Тестовый продавец»",
            inn="7707083893",
            legal_address="г. Москва, ул. Тестовая, д. 1",
            email="seller@example.ru",
            phone="+7 (495) 111-22-33",
        )
        response = self._get_page()

        self.assertContains(response, "ИНН: 7707083893.")
        self.assertContains(response, "ООО «Тестовый продавец»")
        self.assertContains(response, "seller-requisites")

    def test_contacts_token(self):
        SellerProfile.objects.create(
            short_name="ООО «Контакты»",
            full_name="Общество с ограниченной ответственностью «Контакты»",
            inn="7707083893",
            legal_address="г. Москва",
            email="seller@example.ru",
        )
        InfoSection.objects.create(
            info=self.page,
            heading="Контакты",
            body="[[КОНТАКТЫ]]",
            sort_order=3,
        )
        response = self._get_page()

        self.assertContains(response, 'class="seller-contacts"')
        self.assertContains(response, "seller@example.ru")

    def test_inactive_page_is_404(self):
        self.page.is_active = False
        self.page.save()

        self.assertEqual(self._get_page().status_code, 404)

    def test_unknown_slug_is_404(self):
        response = self.client.get("/info/no-such-page/")

        self.assertEqual(response.status_code, 404)

    def test_offer_and_privacy_redirect_to_legal_tabs(self):
        for url_name, tab in (("shop:offer", "offer"), ("shop:privacy", "privacy")):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertRedirects(
                    response,
                    f"{reverse('shop:legal')}?tab={tab}",
                    status_code=301,
                )

    def test_info_offer_redirects_to_legal_tab(self):
        response = self.client.get("/info/offer/")

        self.assertRedirects(
            response,
            f"{reverse('shop:legal')}?tab=offer",
            status_code=301,
        )

    def test_legal_page_shows_tabs_and_first_document(self):
        response = self.client.get(reverse("shop:legal"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Правовая информация")
        self.assertEqual(
            [tab["slug"] for tab in response.context["tabs"]],
            ["offer", "privacy", "terms-test"],
        )
        self.assertEqual(response.context["active"].slug, "offer")
        self.assertContains(response, "1. Общие положения")
        self.assertNotContains(response, "2. Какие данные обрабатываются")

    def test_legal_page_selects_tab_from_query(self):
        response = self.client.get(reverse("shop:legal"), {"tab": "privacy"})

        self.assertEqual(response.context["active"].slug, "privacy")
        self.assertContains(response, "2. Какие данные обрабатываются")
        self.assertNotContains(response, "1. Общие положения")

    def test_legal_page_unknown_tab_falls_back_to_first(self):
        response = self.client.get(reverse("shop:legal"), {"tab": "no-such-tab"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active"].slug, "offer")

    def test_legal_page_skips_inactive_pages(self):
        privacy = Info.objects.get(slug="privacy")
        privacy.is_active = False
        privacy.save()

        response = self.client.get(reverse("shop:legal"))

        slugs = [tab["slug"] for tab in response.context["tabs"]]
        self.assertNotIn("privacy", slugs)

    def test_new_info_object_appears_as_tab(self):
        Info.objects.create(
            kind=Info.Kind.DELIVERY,
            title="Доставка и оплата",
            slug="delivery-test",
        )

        response = self.client.get(reverse("shop:legal"))

        tabs = {tab["slug"]: tab for tab in response.context["tabs"]}
        self.assertIn("delivery-test", tabs)
        self.assertEqual(tabs["delivery-test"]["label"], "Доставка и оплата")
        self.assertContains(response, "Доставка и оплата")

    def test_legal_page_empty_state(self):
        Info.objects.all().delete()

        response = self.client.get(reverse("shop:legal"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Документы пока не опубликованы")
        self.assertEqual(response.context["tabs"], [])

    def test_html_in_text_is_escaped(self):
        section = self.page.sections.first()
        section.body = "<script>alert(1)</script>"
        section.save()

        response = self._get_page()
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(response, "<script>alert(1)</script>")

    def test_admin_pages_render(self):
        user = get_user_model().objects.create_superuser(
            username="info-admin", password="test-only",  # noqa: S106
        )
        self.client.force_login(user)
        offer = Info.objects.get(slug="offer")

        for url in (
            "/admin/shop/info/",
            "/admin/shop/info/add/",
            f"/admin/shop/info/{self.page.pk}/change/",
            f"/admin/shop/info/{offer.pk}/change/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_legacy_page_cannot_be_deactivated(self):
        from .admin import InfoAdminForm

        offer = Info.objects.get(slug="offer")
        form = InfoAdminForm(
            instance=offer,
            data={
                "kind": offer.kind,
                "title": offer.title,
                "slug": offer.slug,
                "revision_date": offer.revision_date.isoformat(),
                "notice": offer.notice,
                # is_active не передан — форма пытается снять страницу с публикации
            },
        )

        self.assertFalse(form.is_valid())
        self.assertIn("is_active", form.errors)

    def test_slug_is_generated_from_title(self):
        page = Info.objects.create(kind=Info.Kind.DELIVERY, title="Доставка и оплата")

        self.assertEqual(page.slug, "dostavka-i-oplata")

    def test_generated_slug_is_unique(self):
        first = Info.objects.create(kind=Info.Kind.RETURNS, title="Гарантия")
        second = Info.objects.create(kind=Info.Kind.RETURNS, title="Гарантия")

        self.assertEqual(first.slug, "garantiya")
        self.assertEqual(second.slug, "garantiya-2")


class PriceBatchAdminTestCase(TestCase):
    """Пакетное редактирование цен категории через Excel в админке."""

    @classmethod
    def setUpTestData(cls):
        cls.root = Category.objects.add_root(
            create_kwargs={"name": "Инструмент"}
        )
        cls.leaf = Category.objects.add_child(
            cls.root, create_kwargs={"name": "Свёрла"}
        )
        cls.other_leaf = Category.objects.add_child(
            cls.root, create_kwargs={"name": "Фрезы"}
        )
        cls.p1 = cls._product("PB-001", "Сверло 6 мм", cls.leaf, Decimal("100.00"))
        cls.p2 = cls._product("PB-002", "Сверло 8 мм", cls.leaf, Decimal("250.50"))
        cls.hidden = cls._product(
            "PB-003", "Сверло скрытое", cls.leaf, None, is_active=False
        )
        cls.foreign = cls._product(
            "PB-004", "Фреза", cls.other_leaf, Decimal("10.00")
        )
        cls.admin_user = get_user_model().objects.create_superuser(
            username="price-batch-admin",
            password="test-only",  # noqa: S106
        )

    @classmethod
    def _product(cls, sku, name, category, price, is_active=True):
        return Product.objects.create(
            sku=sku,
            name=name,
            category=category,
            price=price,
            is_active=is_active,
            attributes={},
        )

    def setUp(self):
        self.client.force_login(self.admin_user)

    def _url(self, name, *args):
        return reverse(f"admin:{name}", args=args)

    def _workbook(self, rows, headers=EXPORT_HEADERS):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(list(headers))
        for row in rows:
            sheet.append(list(row))
        buffer = BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _upload(self, content, name="prices.xlsx"):
        return SimpleUploadedFile(
            name,
            content,
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )

    def _preview(self, rows, headers=EXPORT_HEADERS):
        return self._preview_content(self._workbook(rows, headers))

    def _preview_content(self, content):
        return self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {
                "action": "preview",
                "file": self._upload(content),
            },
        )

    def _with_cached(self, content, cells):
        """
        Подставляет сохранённые результаты формул в xlsx.

        openpyxl не вычисляет формулы, поэтому для тестов правим XML.
        cells: {"C2": (значение, тип)}; тип: None, "e" или "str".
        """
        with ZipFile(BytesIO(content)) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}

        xml = parts["xl/worksheets/sheet1.xml"].decode("utf-8")
        for ref, (value, cell_type) in cells.items():
            pattern = re.compile(rf'(<c r="{ref}"[^>]*>)(.*?)(</c>)', re.DOTALL)
            match = pattern.search(xml)
            if match is None:
                raise AssertionError(f"Не найдена ячейка {ref}")

            opening = re.sub(r'\s+t="[^"]*"', "", match.group(1))
            if cell_type:
                opening = opening[:-1] + f' t="{cell_type}">'
            body = re.sub(
                r"<v\s*/>|<v>.*?</v>",
                "",
                match.group(2),
                flags=re.DOTALL,
            )
            body += f"<v>{value}</v>"
            xml = (
                f"{xml[:match.start()]}{opening}{body}"
                f"{match.group(3)}{xml[match.end():]}"
            )

        parts["xl/worksheets/sheet1.xml"] = xml.encode("utf-8")
        buffer = BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            for name, blob in parts.items():
                archive.writestr(name, blob)
        return buffer.getvalue()

    # ---- экспорт ----
    def test_export_contains_headers_and_products(self):
        response = self.client.get(
            self._url("shop_category_price_download", self.leaf.pk)
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(".xlsx", response["Content-Disposition"])

        workbook = load_workbook(BytesIO(response.content), data_only=True)
        sheet = workbook.active
        headers = [
            sheet.cell(row=1, column=column).value
            for column in range(1, len(EXPORT_HEADERS) + 1)
        ]
        self.assertEqual(headers, list(EXPORT_HEADERS))

        rows = {
            sheet.cell(row=row_number, column=2).value: sheet.cell(
                row=row_number, column=3
            ).value
            for row_number in range(2, sheet.max_row + 1)
        }
        self.assertEqual(rows["PB-001"], 100.0)
        self.assertEqual(rows["PB-002"], 250.5)
        self.assertIsNone(rows["PB-003"])
        self.assertNotIn("PB-004", rows)

    def test_export_uploaded_back_has_no_changes(self):
        exported = self.client.get(
            self._url("shop_category_price_download", self.leaf.pk)
        )
        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {
                "action": "preview",
                "file": self._upload(exported.content),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Цены не изменились")
        self.assertIsNone(response.context["preview_token"])

    def test_export_for_parent_category_redirects(self):
        response = self.client.get(
            self._url("shop_category_price_download", self.root.pk)
        )

        self.assertEqual(response.status_code, 302)

    # ---- доступ ----
    def test_page_requires_login(self):
        self.client.logout()

        response = self.client.get(
            self._url("shop_category_price_batch", self.leaf.pk)
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_view_only_staff_can_download_but_not_upload(self):
        staff = get_user_model().objects.create_user(
            username="price-batch-viewer",
            password="test-only",  # noqa: S106
            is_staff=True,
        )
        staff.user_permissions.add(
            Permission.objects.get(
                codename="view_product",
                content_type__app_label="shop",
            )
        )
        self.client.force_login(staff)

        page = self.client.get(
            self._url("shop_category_price_batch", self.leaf.pk)
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Недостаточно прав")
        self.assertNotContains(page, "Проверить файл")

        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {
                "action": "preview",
                "file": self._upload(self._workbook([("Сверло 6 мм", "PB-001", "1")])),
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_category_change_form_has_price_link(self):
        response = self.client.get(
            self._url("shop_category_change", self.leaf.pk)
        )

        self.assertContains(response, "Цены (Excel)")
        self.assertContains(
            response,
            self._url("shop_category_price_batch", self.leaf.pk),
        )

    def test_category_changelist_renders_prices_column(self):
        response = self.client.get(self._url("shop_category_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Цены")

    def test_parent_category_page_redirects(self):
        response = self.client.get(
            self._url("shop_category_price_batch", self.root.pk),
            follow=True,
        )

        self.assertContains(response, "только для конечных категорий")

    # ---- предпросмотр и применение ----
    def test_preview_then_apply_updates_prices_and_updated_at(self):
        before = self.p1.updated_at

        response = self._preview(
            [
                ("Сверло 6 мм", "PB-001", "123,45"),
                ("Сверло 8 мм", "PB-002", ""),
                ("Сверло скрытое", "PB-003", "77"),
            ]
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Применить изменения")
        token = response.context["preview_token"]
        self.assertTrue(token)

        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))
        self.assertEqual(self.p2.price, Decimal("250.50"))

        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
        )
        self.assertEqual(response.status_code, 302)

        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.hidden.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("123.45"))
        self.assertEqual(self.p2.price, Decimal("250.50"))
        self.assertEqual(self.hidden.price, Decimal("77.00"))
        self.assertFalse(self.hidden.is_active)
        self.assertGreater(self.p1.updated_at, before)
        self.assertTrue(
            LogEntry.objects.filter(
                object_id=self.leaf.pk,
                object_repr=str(self.leaf),
                change_message__contains="Массовое изменение цен",
            ).exists()
        )

    def test_blank_and_same_prices_are_not_staged(self):
        response = self._preview(
            [
                ("Сверло 6 мм", "PB-001", ""),
                ("Сверло 8 мм", "PB-002", "250,50"),
            ]
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["preview_token"])
        self.assertContains(response, "Цены не изменились")

    def test_foreign_sku_is_rejected(self):
        response = self._preview([("Фреза", "PB-004", "20")])

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["preview_token"])
        self.assertContains(response, "относится к категории")
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.price, Decimal("10.00"))

    def test_unknown_sku_is_rejected(self):
        response = self._preview([("Неизвестный", "PB-999", "20")])

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не найден в базе")
        self.assertIsNone(response.context["preview_token"])

    def test_negative_price_is_rejected(self):
        response = self._preview([("Сверло 6 мм", "PB-001", "-5")])

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не может быть отрицательной")
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_duplicate_sku_is_rejected(self):
        response = self._preview(
            [
                ("Сверло 6 мм", "PB-001", "1"),
                ("Сверло 6 мм", "PB-001", "2"),
            ]
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "артикул уже указан в строке")
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_reordered_headers_and_aliases_are_supported(self):
        response = self._preview(
            [("321,00", "Сверло 6 мм", "PB-001")],
            headers=("Цена (руб.)", "Название", "Артикул"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Применить изменения")
        token = response.context["preview_token"]
        self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
        )
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("321.00"))

    def test_unsupported_extension_is_rejected(self):
        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {
                "action": "preview",
                "file": SimpleUploadedFile("prices.xls", b"not-an-xlsx"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "формате .xlsx")

    def test_stale_preview_token_does_not_change_prices(self):
        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": "stale-token"},
            follow=True,
        )

        self.assertContains(response, "Предпросмотр устарел")
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_cancel_clears_pending_preview(self):
        response = self._preview([("Сверло 6 мм", "PB-001", "123")])
        token = response.context["preview_token"]

        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "cancel", "token": token},
            follow=True,
        )
        self.assertContains(response, "Изменения отменены")

        response = self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
            follow=True,
        )
        self.assertContains(response, "Предпросмотр устарел")
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    # ---- формулы и лишние колонки ----
    def test_formula_price_uses_cached_value_and_rounds(self):
        content = self._workbook([("Сверло 6 мм", "PB-001", "=100/3")])
        content = self._with_cached(content, {"C2": ("33.3333333333", None)})

        response = self._preview_content(content)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Применить изменения")
        self.assertContains(response, "33,33")
        self.assertContains(response, "округлено")
        self.assertEqual(response.context["result"].rounded, 1)
        token = response.context["preview_token"]
        self.assertTrue(token)

        self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
        )
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("33.33"))

    def test_formula_without_cached_value_is_rejected(self):
        content = self._workbook([("Сверло 6 мм", "PB-001", "=100/3")])

        response = self._preview_content(content)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "формула цены не рассчитана")
        self.assertIsNone(response.context["preview_token"])
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_formula_error_is_rejected(self):
        content = self._workbook([("Сверло 6 мм", "PB-001", "=1/0")])
        content = self._with_cached(content, {"C2": ("#DIV/0!", "e")})

        response = self._preview_content(content)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "#DIV/0!")
        self.assertIsNone(response.context["preview_token"])
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_formula_empty_string_means_no_change(self):
        content = self._workbook(
            [("Сверло 6 мм", "PB-001", '=IF(1=1,"","")')]
        )
        content = self._with_cached(content, {"C2": ("", "str")})

        response = self._preview_content(content)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "вернула пустое значение")
        self.assertContains(response, "Цены не изменились")
        self.assertIsNone(response.context["preview_token"])

    def test_sku_formula_without_cached_value_is_rejected(self):
        content = self._workbook(
            [("Сверло 6 мм", '=CONCAT("PB-", "001")', "123")]
        )

        response = self._preview_content(content)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "формула артикула не рассчитана")
        self.assertIsNone(response.context["preview_token"])
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_sku_formula_with_cached_value_is_accepted(self):
        content = self._workbook(
            [("Сверло 6 мм", '=CONCAT("PB-", "001")', "123")]
        )
        content = self._with_cached(content, {"B2": ("PB-001", "str")})

        response = self._preview_content(content)

        self.assertContains(response, "Применить изменения")
        token = response.context["preview_token"]
        self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
        )
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("123.00"))

    def test_extra_columns_are_ignored(self):
        response = self._preview(
            [("15", "321,00", "PB-001", "Сверло 6 мм", "=A2*2")],
            headers=(
                "Наценка",
                "Цена",
                "Артикул",
                "Название товара",
                "Комментарий",
            ),
        )

        self.assertContains(response, "Применить изменения")
        self.assertContains(response, "Цена берётся из колонки")
        token = response.context["preview_token"]
        self.client.post(
            self._url("shop_category_price_batch", self.leaf.pk),
            {"action": "apply", "token": token},
        )
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("321.00"))

    def test_duplicate_price_columns_are_rejected(self):
        response = self._preview(
            [("Сверло 6 мм", "PB-001", "123", "456")],
            headers=("Название товара", "Артикул", "Цена", "Цена"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "несколько колонок с ценой")
        self.assertIsNone(response.context["preview_token"])
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    def test_manual_three_decimal_price_is_rejected(self):
        response = self._preview([("Сверло 6 мм", "PB-001", "100.999")])

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не больше двух знаков")
        self.assertIsNone(response.context["preview_token"])
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.price, Decimal("100.00"))

    # ---- разбор цен ----
    def test_parse_price_formats(self):
        self.assertEqual(parse_price("1 234,56 ₽"), Decimal("1234.56"))
        self.assertEqual(parse_price("1,234.56"), Decimal("1234.56"))
        self.assertEqual(parse_price("100"), Decimal("100.00"))
        self.assertIsNone(parse_price(""))
        with self.assertRaises(ValueError):
            parse_price("100.999")


class CurrencyPricingTestCase(TestCase):
    """Формула пересчёта и хранение базовой цены в валюте."""

    @classmethod
    def setUpTestData(cls):
        cls.root = Category.objects.add_root(create_kwargs={"name": "Инструмент"})
        cls.currency = Currency.objects.create(
            code="CNY", name="Юань", rate=Decimal("12.000000"),
        )
        cls.leaf = Category.objects.add_child(
            cls.root, create_kwargs={"name": "Свёрла"},
        )
        cls.leaf.currency = cls.currency
        cls.leaf.markup_percent = Decimal("15")
        cls.leaf.save()

    def test_formula_and_rounding(self):
        self.assertEqual(compute_price("10", "12", "15"), Decimal("138.00"))
        self.assertEqual(compute_price("1", "10.005", 0), Decimal("10.01"))
        self.assertEqual(compute_price("0", "12", 15), Decimal("0.00"))

    def test_derive_is_inverse(self):
        base = derive_base_price(Decimal("138.00"), "12", "15")
        self.assertEqual(base, Decimal("10.0000"))
        self.assertEqual(compute_price(base, "12", "15"), Decimal("138.00"))

    def test_invalid_rate_is_rejected(self):
        with self.assertRaises(ValueError):
            compute_price("10", "0", 0)

    def test_save_computes_price_from_base(self):
        product = Product.objects.create(
            sku="CUR-1", name="Сверло", category=self.leaf,
            base_price=Decimal("10"), is_active=True, attributes={},
        )
        self.assertEqual(product.price, Decimal("138.00"))

    def test_price_follows_base_price(self):
        product = Product.objects.create(
            sku="CUR-2", name="Сверло", category=self.leaf,
            base_price=Decimal("10"), is_active=True, attributes={},
        )
        product.base_price = Decimal("20")
        product.save()
        self.assertEqual(product.price, Decimal("276.00"))

    def test_active_product_in_currency_category_requires_base_price(self):
        product = Product(
            sku="CUR-3", name="Сверло", category=self.leaf,
            is_active=True, attributes={},
        )
        with self.assertRaises(ValidationError) as ctx:
            product.full_clean()
        self.assertIn("base_price", ctx.exception.message_dict)

    def test_currency_is_allowed_on_leaf_only(self):
        self.root.currency = self.currency
        with self.assertRaises(ValidationError) as ctx:
            self.root.full_clean()
        self.assertIn("currency", ctx.exception.message_dict)


class CurrencyAdminTestCase(TestCase):
    """Пересчёт по курсу и базовые цены в админке."""

    @classmethod
    def setUpTestData(cls):
        cls.root = Category.objects.add_root(create_kwargs={"name": "Инструмент"})
        cls.currency = Currency.objects.create(
            code="CNY", name="Юань", rate=Decimal("10.000000"),
        )
        cls.leaf = Category.objects.add_child(
            cls.root, create_kwargs={"name": "Свёрла"},
        )
        cls.leaf.currency = cls.currency
        cls.leaf.markup_percent = Decimal("15")
        cls.leaf.save()
        cls.product = Product.objects.create(
            sku="CUR-ADM", name="Сверло 6 мм", category=cls.leaf,
            base_price=Decimal("100"), is_active=True, attributes={},
        )
        cls.admin_user = get_user_model().objects.create_superuser(
            username="currency-admin",
            password="test-only",  # noqa: S106
        )

    def setUp(self):
        self.client.force_login(self.admin_user)

    def _url(self, name, *args):
        return reverse(f"admin:{name}", args=args)

    def test_save_computes_ruble_price(self):
        self.assertEqual(self.product.price, Decimal("1150.00"))

    def test_recalc_page_applies_new_rate(self):
        self.currency.rate = Decimal("12.000000")
        self.currency.save()
        url = self._url("shop_currency_recalc", self.currency.pk)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["preview"].changed, 1)

        response = self.client.post(url, {"action": "apply"})
        self.assertRedirects(response, url)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1380.00"))
        self.assertTrue(
            LogEntry.objects.filter(
                change_message__contains="Пересчёт цен",
            ).exists()
        )

    def test_recalc_is_idempotent(self):
        apply_recalc(currency=self.currency)
        apply_recalc(currency=self.currency)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1150.00"))

    def test_fill_base_prices_from_current_price(self):
        product = Product.objects.create(
            sku="CUR-FILL", name="Сверло 8 мм", category=self.leaf,
            price=Decimal("500"), is_active=True, attributes={},
        )
        url = self._url("shop_category_currency", self.leaf.pk)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CUR-FILL")
        self.assertEqual(response.context["preview"].changes[0].product_id, product.pk)

        response = self.client.post(url, {"action": "fill"})
        self.assertRedirects(response, url)
        product.refresh_from_db()
        self.assertEqual(product.base_price, Decimal("43.4783"))
        self.assertEqual(product.price, Decimal("500.00"))

    def test_price_is_readonly_for_currency_category(self):
        from django.contrib import admin as django_admin

        from .admin import ProductAdmin

        model_admin = ProductAdmin(Product, django_admin.site)
        readonly = model_admin.get_readonly_fields(None, self.product)
        self.assertIn("price", readonly)

    def test_excel_batch_is_blocked_for_currency_category(self):
        with self.assertRaises(PriceImportError):
            build_price_workbook(self.leaf)

        response = self.client.get(
            self._url("shop_category_price_batch", self.leaf.pk)
        )
        self.assertEqual(response.status_code, 302)

    def test_raise_prices_skips_currency_category(self):
        out = StringIO()
        call_command("raise_prices", stdout=out)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1150.00"))
        self.assertIn("Пропущено", out.getvalue())

    def test_preview_recalc_does_not_write(self):
        self.currency.rate = Decimal("12.000000")
        self.currency.save()
        preview = preview_recalc(currency=self.currency)
        self.assertEqual(preview.changed, 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1150.00"))

    def test_category_markup_is_applied_on_recalculate(self):
        self.leaf.markup_percent = Decimal("20")
        self.leaf.save()
        updated = recalculate_category(self.leaf)
        self.assertEqual(len(updated), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1200.00"))

    def test_fill_preview_is_empty_after_fill(self):
        product = Product.objects.create(
            sku="CUR-FILL-2", name="Сверло 10 мм", category=self.leaf,
            price=Decimal("230"), is_active=False, attributes={},
        )
        apply_fill_base_prices(self.leaf)
        preview = preview_fill_base_prices(self.leaf)
        self.assertFalse(preview.has_changes)
        product.refresh_from_db()
        self.assertIsNotNone(product.base_price)

    def test_category_page_requires_currency(self):
        plain = Category.objects.add_child(
            self.root, create_kwargs={"name": "Фрезы"},
        )
        response = self.client.get(self._url("shop_category_currency", plain.pk))
        self.assertEqual(response.status_code, 302)

    def test_category_change_form_renders_currency_fields(self):
        response = self.client.get(
            self._url("shop_category_change", self.leaf.pk)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Наценка")
        self.assertContains(response, "CNY")

    def test_product_change_form_renders_base_price(self):
        response = self.client.get(
            self._url("shop_product_change", self.product.pk)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Базовая цена в валюте")

    def test_category_change_recalculates_on_markup_update(self):
        response = self.client.post(
            self._url("shop_category_change", self.leaf.pk),
            {
                "name": self.leaf.name,
                "description": "",
                "is_active": "on",
                "currency": self.currency.pk,
                "markup_percent": "20",
                "treebeard_position": "first-child",
                "treebeard_ref_node": self.root.pk,
                "attribute_links-TOTAL_FORMS": "0",
                "attribute_links-INITIAL_FORMS": "0",
                "attribute_links-MIN_NUM_FORMS": "0",
                "attribute_links-MAX_NUM_FORMS": "1000",
                "sort_rules-TOTAL_FORMS": "0",
                "sort_rules-INITIAL_FORMS": "0",
                "sort_rules-MIN_NUM_FORMS": "0",
                "sort_rules-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal("1200.00"))
