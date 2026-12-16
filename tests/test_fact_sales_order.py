"""Offline regression for the public sample's current-customer fact."""
import json
import runpy
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace


FACT = Path(__file__).resolve().parents[1] / "model/030-Curated/Sales/Orders/FactSalesOrder"


class FactSalesOrderTests(unittest.TestCase):
    def test_customer_history_does_not_inflate_fact_grain_or_revenue(self):
        fact = json.loads(FACT.with_suffix(".json").read_text(encoding="utf-8"))
        customer_relationship = next(rel for rel in fact["relationships"] if rel["targetLocation"] == 3000)
        self.assertEqual(
            customer_relationship["attributes"], [{"sourceName": "CustomerSID", "targetName": "CustomerSID"}]
        )
        self.assertIn(3000, [source["sourceLocation"] for source in fact["sources"]])
        stages = fact["transformations"]
        self.assertEqual(len(stages), 1, "Do not apply a second lookup to the already-resolved customer")
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                ATTACH DATABASE ':memory:' AS stage;
                CREATE TABLE stage.adventureworks_saleslt_salesorderheader
                    (CustomerID INT, ShipDate TEXT, TotalDue INT);
                INSERT INTO stage.adventureworks_saleslt_salesorderheader
                    VALUES (1, '2026-12-01', 100), (1, '2026-12-01', 75),
                           (1, '2026-12-02', 20), (2, NULL, 40), (3, NULL, 60);
                ATTACH DATABASE ':memory:' AS curated;
                CREATE TABLE curated.masterdata_customer_dimcustomer
                    (CustomerSID INT, CustomerID INT, SourceSystem TEXT, __IsCurrent INT);
                INSERT INTO curated.masterdata_customer_dimcustomer
                    VALUES (100, 1, 'AdventureWorks_US', 0), (101, 1, 'AdventureWorks_US', 1),
                           (500, 1, 'OtherSource', 1), (102, 2, 'AdventureWorks_US', 0);
            """)
            db.create_function("date_format", 2, lambda date, _fmt: date.replace("-", "") if date else None)
            db.create_function("int", 1, lambda date: int(date) if date else None)
            # Execute the authored function against SQLite, stripping only the
            # Spark-specific catalog prefix. This does not certify Delta I/O.
            def sql(query):
                return db.execute(query.replace("fixture.", "")).fetchall()

            notebook = runpy.run_path(
                str(FACT.parent / stages[0]["function"]["source"]),
                init_globals={"spark": SimpleNamespace(sql=sql), "catalog": SimpleNamespace(name="fixture")},
            )
            self.assertCountEqual(
                notebook["business_function"],
                [(101, 20261201, 175), (101, 20261202, 20), (-1, 0, 100)],
            )
