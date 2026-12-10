"""Generic row archive for one encounter tree.

The tree is discovered from the PostgreSQL catalog rather than a hand-kept
list, so a new table that hangs off an encounter (or off its tasks, grades,
packages...) is archived automatically instead of being silently cascaded
away or blocking the delete.

Rules per foreign key reaching an archived table:

* CASCADE / NO ACTION / RESTRICT: the child row belongs to the tree. It is
  snapshotted, deleted explicitly (children before parents) and re-inserted
  on restore (parents before children).
* SET NULL / SET DEFAULT: the child row is outside the tree (source records
  such as ``remidio_exams``, audit rows such as workbench sessions). Only the
  link value is recorded so restore can reconnect it.

Every table in the tree must have a single integer ``id`` primary key; that
is checked rather than assumed.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.orm import Session

from .errors import EncounterExclusionError

ROOT_TABLE = "patient_encounters"
TREE_ACTIONS = frozenset({"c", "a", "r"})
LINK_ACTIONS = frozenset({"n", "d"})

_CHILD_FKS_SQL = text(
    """
    SELECT c.conrelid::regclass::text AS child,
           a.attname AS col,
           c.confdeltype AS action,
           array_length(c.conkey, 1) AS width,
           pa.attname AS ref_col
    FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[1]
    WHERE c.contype = 'f' AND c.confrelid = to_regclass(:parent)
    ORDER BY 1, 2
    """
)

_PK_SQL = text(
    """
    SELECT array_agg(a.attname::text) AS cols
    FROM pg_index i
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
    WHERE i.indrelid = to_regclass(:table) AND i.indisprimary
    """
)


@dataclass
class ArchivePlan:
    """Rows to move out, in delete order, plus links to reconnect on restore."""

    delete_order: list[str]
    tree_ids: dict[str, set[int]]
    links: list[tuple[str, str, int, int]] = field(default_factory=list)  # (table, column, row_id, old value)

    def counts(self) -> dict[str, int]:
        return {table: len(self.tree_ids[table]) for table in self.delete_order}


def _q(db: Session, name: str) -> str:
    return db.get_bind().dialect.identifier_preparer.quote(name)


def _child_fks(db: Session, parent: str, cache: dict[str, list]) -> list:
    if parent not in cache:
        cache[parent] = list(db.execute(_CHILD_FKS_SQL, {"parent": parent}).mappings())
    return cache[parent]


def _require_id_pk(db: Session, table: str) -> None:
    cols = db.execute(_PK_SQL, {"table": table}).scalar()
    if cols != ["id"]:
        raise EncounterExclusionError(f"Table {table} has no single id primary key; cannot archive it safely.")


def plan_encounter_archive(db: Session, encounter_id: int) -> ArchivePlan:
    tree_ids: dict[str, set[int]] = defaultdict(set)
    tree_ids[ROOT_TABLE].add(int(encounter_id))
    edges: set[tuple[str, str]] = set()  # (child, parent): child rows must go first
    links: dict[tuple[str, str, int], int] = {}
    pending: dict[str, set[int]] = {ROOT_TABLE: {int(encounter_id)}}
    fk_cache: dict[str, list] = {}

    while pending:
        parent, ids = pending.popitem()
        for fk in _child_fks(db, parent, fk_cache):
            if fk["width"] != 1 or fk["ref_col"] != "id":
                raise EncounterExclusionError(
                    f"Foreign key {fk['child']}.{fk['col']} -> {parent} is not a single-column id reference."
                )
            child, col = fk["child"], fk["col"]
            rows = db.execute(
                text(f"SELECT id, {_q(db, col)} AS ref FROM {_q(db, child)} WHERE {_q(db, col)} = ANY(:ids)"),
                {"ids": list(ids)},
            ).all()
            if not rows:
                continue
            if fk["action"] in LINK_ACTIONS:
                for row_id, ref in rows:
                    links[(child, col, int(row_id))] = int(ref)
                continue
            if fk["action"] not in TREE_ACTIONS:
                raise EncounterExclusionError(f"Unsupported delete rule on {child}.{col}.")
            if child != parent:
                edges.add((child, parent))
            new_ids = {int(row_id) for row_id, _ in rows} - tree_ids[child]
            if new_ids:
                tree_ids[child] |= new_ids
                pending.setdefault(child, set()).update(new_ids)

    for table in tree_ids:
        _require_id_pk(db, table)
        # Order on every FK inside the tree, including SET NULL ones, so restore
        # re-inserts referenced rows first (e.g. grades before event items).
        for fk in _child_fks(db, table, fk_cache):
            if fk["child"] in tree_ids and fk["child"] != table:
                edges.add((fk["child"], table))

    # Kahn's algorithm: a table can be deleted once no remaining table references it.
    remaining = set(tree_ids)
    order: list[str] = []
    while remaining:
        ready = sorted(
            table for table in remaining
            if not any(child in remaining and parent == table for child, parent in edges)
        )
        if not ready:
            raise EncounterExclusionError(f"Cyclic references among {sorted(remaining)}; cannot order the archive.")
        order.extend(ready)
        remaining -= set(ready)

    kept_links = [
        (table, col, row_id, value)
        for (table, col, row_id), value in sorted(links.items())
        if row_id not in tree_ids.get(table, set())
    ]
    return ArchivePlan(delete_order=order, tree_ids=dict(tree_ids), links=kept_links)


def snapshot_rows(db: Session, plan: ArchivePlan) -> dict[str, list[tuple[int, dict]]]:
    snapshots: dict[str, list[tuple[int, dict]]] = {}
    for table in plan.delete_order:
        rows = db.execute(
            text(f"SELECT t.id, to_jsonb(t) FROM {_q(db, table)} t WHERE t.id = ANY(:ids) ORDER BY t.id"),
            {"ids": sorted(plan.tree_ids[table])},
        ).all()
        if len(rows) != len(plan.tree_ids[table]):
            raise EncounterExclusionError(f"Rows in {table} changed while archiving; retry.")
        snapshots[table] = [(int(row_id), row_json) for row_id, row_json in rows]
    return snapshots


def delete_tree(db: Session, plan: ArchivePlan) -> None:
    for table in plan.delete_order:
        ids = sorted(plan.tree_ids[table])
        result = db.execute(text(f"DELETE FROM {_q(db, table)} WHERE id = ANY(:ids)"), {"ids": ids})
        if result.rowcount != len(ids):
            raise EncounterExclusionError(f"Expected to delete {len(ids)} rows from {table}, deleted {result.rowcount}.")


def reinsert_rows(db: Session, exclusion_id: int, tables_parent_first: list[str]) -> None:
    for table in tables_parent_first:
        db.execute(
            text(
                f"INSERT INTO {_q(db, table)} "
                f"SELECT (jsonb_populate_record(NULL::{_q(db, table)}, r.row_json)).* "
                "FROM encounter_exclusion_rows r "
                "WHERE r.exclusion_id = :exclusion_id AND r.table_name = :table AND r.action = 'deleted' "
                "ORDER BY r.row_id"
            ),
            {"exclusion_id": exclusion_id, "table": table},
        )


def relink_row(db: Session, table: str, column: str, row_id: int, value: int) -> None:
    """Reconnect a SET NULL link, only if nothing has re-pointed it since."""
    col = _q(db, column)
    db.execute(
        text(
            f"UPDATE {_q(db, table)} SET {col} = :value "
            f"WHERE id = :row_id AND {col} IS NULL"
        ),
        {"value": value, "row_id": row_id},
    )
