import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lenta import audit, check_match, load_profile, plan, quantity, share, validate_profile


class Fake:
    def __init__(self):
        self.calls = []

    def call(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "product_details":
            return {"item": {"id": args["id"], "name": "Рис", "price": 55,
                             "isWeight": True, "weightGrams": 250, "stock": 9}}
        if tool == "cart_link_create":
            return {"url": "https://example.invalid"}
        raise AssertionError(tool)


class Checks(unittest.TestCase):
    def setUp(self):
        self.c = Fake()
        self.row = dict(id=17, request="Рис", matched=True, exact=True, grams=750)
        self.doc = {"storeId": 123, "rows": [self.row]}
        self.empty = {"version": 1, "rules": []}
        self.snap = dict(reloaded=True, delivery_verified=True,
                         active=[{"id": 17, "grams": 750}], unavailable=[])

    def test_plan_is_read_only(self):
        report = plan(self.c, self.doc, self.empty)
        self.assertEqual(self.c.calls, [("product_details", {"id": 17, "storeId": 123,
                                                             "channel": "lo"})])
        self.assertEqual(report["estimate"], 165)
        share(self.c, report)
        self.assertEqual(self.c.calls[-1], ("cart_link_create", {"items": [{"id": 17, "quantity": 3}]}))

    def test_bad_weight(self):
        for grams in (0, 330, 3000):
            self.row["grams"] = grams
            with self.assertRaises(ValueError):
                share(self.c, plan(self.c, self.doc, self.empty))

    def test_step_and_max(self):
        for limit in ({"step": 2}, {"max": 2}, {"min": 4}):
            with self.assertRaises(ValueError):
                quantity(self.row, dict(isWeight=True, weightGrams=250, saleLimit=limit, stock=9))

    def test_packs(self):
        self.assertEqual(quantity({"packs": 2}, {"stock": 3}), 2)
        with self.assertRaises(ValueError):
            quantity(self.row, {"stock": 8})

    def test_optional_and_unverified(self):
        for edit in (dict(request="Рис?"), dict(matched=False), dict(exact=False)):
            with self.assertRaises(ValueError):
                check_match(self.row | edit, {"name": "Рис"}, self.empty)

    def test_duplicate_sku(self):
        self.doc["rows"].append(self.row)
        with self.assertRaises(ValueError):
            share(self.c, plan(self.c, self.doc, self.empty))

    def test_example_rules(self):
        with patch.dict(os.environ, GROCERY_PROFILE="preferences.example.json"):
            p = load_profile()
        row = dict(self.row, request="Чай листовой", evidence={"крупный лист": "photo"})
        item = dict(name="Чай листовой Пример Б", package="100г")
        self.assertEqual(check_match(row, item, p), [1])
        for bad in ({"name": "Чай"}, {"name": "Чай листовой в пакетиках"},
                    {"brand": "Демо-марка"}, {"package": "50 г"}):
            with self.assertRaises(ValueError):
                check_match(row, item | bad, p)
        with self.assertRaises(ValueError):
            check_match(row | {"evidence": {}}, item, p)
        check_match(self.row | {"request": "Салфетки для экрана"}, {"name": "Демо-марка"}, p)

    def test_bad_profile(self):
        with self.assertRaises(ValueError):
            validate_profile({"version": 1, "rules": [{"excldue": ["a"]}]})
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, GROCERY_PROFILE=str(Path(d) / "missing.json")):
                with self.assertRaises(FileNotFoundError):
                    load_profile()

    def test_audit(self):
        self.snap["active"].append({"id": 49, "packs": 1})
        self.assertEqual(audit(self.doc, self.snap), {"errors": [], "other_active": [49]})
        for edit in (dict(active=[]), dict(unavailable=[17]), dict(active=self.snap["active"] * 2),
                     dict(active=[{"id": 17, "grams": 250}])):
            self.assertTrue(audit(self.doc, self.snap | edit)["errors"])
        for key in ("reloaded", "delivery_verified"):
            with self.assertRaises(ValueError):
                audit(self.doc, self.snap | {key: False})


if __name__ == "__main__":
    unittest.main()
