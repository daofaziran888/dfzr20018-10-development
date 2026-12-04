"""Durable module records; a write transaction holds its snapshot through validation.

Provides cross-module reference checking for data integrity across the 18 business modules.
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.seed import SEED_ROWS

# Cross-module reference integrity map: (source_module, ref_field) -> target_module
_CROSS_REFS: dict[str, dict[str, str]] = {
    "cultivation": {"关联地块": "plot"},
    "pesticide": {"关联地块": "plot"},
    "fertilizer": {"关联地块": "plot"},
    "irrigation": {"关联地块": "plot"},
    "growth": {"关联地块": "plot"},
    "harvest": {"关联地块": "plot", "种源编号": "seed_source"},
    "processing": {"关联采收批次": "harvest"},
    "quality_test": {"关联采收批次": "harvest", "关联加工批次": "processing"},
    "warehouse": {"关联检测报告": "quality_test"},
    "trace_code": {"关联仓储批次": "warehouse", "关联检测报告": "quality_test"},
    "purchase": {"关联仓储批次": "warehouse"},
    "shipment": {"关联订单": "purchase", "关联仓储批次": "warehouse"},
    "return_order": {"关联发运单": "shipment", "关联订单": "purchase"},
    "annual_output": {"关联采收批次": "harvest", "关联地块": "plot"},
    "fresh_receipt": {"关联采收批次": "harvest"},
    "fresh_supplement": {
        "关联采收批次": "harvest",
        "关联加工记录": "processing",
        "关联鲜料撤销回执": "fresh_receipt",
    },
}

# Modules that are intentionally outside the 18 headline business modules but
# still participate in the withdrawal workflow; they are seeded empty.
_WORKFLOW_MODULES = ["fresh_receipt", "fresh_supplement"]


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ]
                + [(name, "[]") for name in _WORKFLOW_MODULES],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, *modules):
        """Open a write transaction spanning one or more modules.

        The records of every named module are loaded up front and written back
        together when the block exits, so a business action can update a
        downstream receipt without leaving a half-written chain behind.
        """
        modules = tuple(dict.fromkeys(modules))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = {module: self.read(db, module) for module in modules}
            token = self.active.set((db, snapshot))
            try:
                yield
                for module in modules:
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(snapshot[module], ensure_ascii=False), module),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted([*SEED_ROWS, *_WORKFLOW_MODULES])

    def rows(self, module):
        active = self.active.get()
        if active:
            db, snapshot = active
            if module in snapshot:
                return snapshot[module]
            return self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def find_by_field(self, module: str, field: str, value: str) -> dict[str, Any] | None:
        """Find a record in a module by a specific field value."""
        rows = self.rows(module)
        for row in rows:
            if str(row.get(field, "")) == str(value):
                return row
        return None

    def validate_cross_ref(self, module: str, values: dict[str, Any]) -> list[str]:
        """Validate that cross-module reference fields point to existing records."""
        errors = []
        refs = _CROSS_REFS.get(module, {})
        for field, target_module in refs.items():
            ref_value = values.get(field)
            if ref_value and isinstance(ref_value, str) and ref_value.strip():
                target = self.find_by_field(target_module, "登记编号", ref_value)
                if target is None:
                    errors.append(f"{field}={ref_value} 在 {target_module} 模块中不存在")
        return errors

    def get_cross_ref_targets(self, module: str) -> dict[str, str]:
        """Get the cross-reference targets for a given module."""
        return _CROSS_REFS.get(module, {})

    def get_referencing_modules(self, target_module: str) -> list[tuple[str, str]]:
        """Find all modules and fields that reference the given target module."""
        result = []
        for src_module, refs in _CROSS_REFS.items():
            for field, tgt in refs.items():
                if tgt == target_module:
                    result.append((src_module, field))
        return result

    def modules_exist(self, *names: str) -> dict[str, bool]:
        """Check whether each named module has any records."""
        result = {}
        for name in names:
            result[name] = len(self.rows(name)) > 0
        return result

    def query_cross_module(self, source_module: str, source_id: int,
                           target_module: str, link_field: str) -> list[dict[str, Any]]:
        """Query records in target_module that reference the given source entry via link_field.

        For example: find all harvest records that reference a specific plot.
        """
        source_entry = self.find(source_module, source_id)
        if source_entry is None:
            return []
        source_id_value = source_entry.get("登记编号") or str(source_entry.get("id", ""))
        target_rows = self.rows(target_module)
        return [row for row in target_rows
                if str(row.get(link_field, "")) == str(source_id_value)]

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
