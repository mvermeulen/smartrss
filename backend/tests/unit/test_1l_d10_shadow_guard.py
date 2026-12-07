"""Static D10 shadow-row isolation guard across ORM and raw SQL (Milestone 1l-T08, ME-04).

Scans every Python module under backend/src/smartrss/ for:
  1. AST references to `ItemEnrichment` inside functions/methods.
  2. String literals (including `sa.text(...)`) referencing table `item_enrichments`.

Every non-allowlisted site MUST filter on `is_current` or `trial_id`.
Also includes a negative fixture test proving an unscoped raw-SQL `SELECT ... FROM item_enrichments`
is rejected by the guard.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "smartrss"

_RAW_SQL_TABLE_RE = re.compile(r"\b(?:from|join)\s+item_enrichments\b", re.IGNORECASE)
_RAW_SQL_SCOPE_RE = re.compile(r"\b(?:is_current|trial_id)\b", re.IGNORECASE)

# Reviewed explicit allow-list ONLY for schema/ORM metadata and intentional shadow-aware code.
_ORM_ALLOWLIST: set[tuple[str, str]] = {
    ("db/models.py", "ItemEnrichment"),
    ("db/sync_log.py", "_entity_requires_sync"),  # explicitly skips when obj.trial_id is not None
    # Intentional shadow writers/readers that explicitly filter or write trial_id:
    ("worker/stages/shadow_enrich_item.py", "enqueue_shadow_enrich_batch"),
    ("worker/stages/shadow_enrich_item.py", "run_shadow_enrich_item"),
    ("worker/stages/shadow_enrich_item.py", "baseline_matches_trial_and_prompts"),
    ("api/routes/eval.py", "_pair_matches_trial_parity"),
    ("api/routes/eval.py", "_enrichment_to_blind_panel"),
    ("api/routes/eval.py", "_load_trial_vote_records"),
    ("api/routes/eval.py", "_count_trial_pair_stats"),
    ("api/routes/eval.py", "get_next_blind_pair"),
    ("api/routes/eval.py", "submit_vote"),
    ("cli.py", "eval_judge_cmd"),
    # Helper functions that accept an already-scoped ItemEnrichment instance (no DB query):
    ("api/routes/items.py", "_enrichment_to_dto"),
    ("sync/service.py", "_enrichment_to_dto"),
    ("feedback/service.py", "build_item_feedback_snapshot_payload"),
    ("worker/stages/enrich_item.py", "_build_enrichment_row"),
    ("worker/stages/enrich_item.py", "_enrichment_snapshot_from_row"),
    ("worker/stages/enrich_item.py", "_clone_enrichment_for_duplicate"),
}


def find_unscoped_item_enrichment_sites(source_text: str, rel_path: str) -> list[str]:
    """Return violations where ORM or raw-SQL reads item_enrichments without is_current/trial_id."""
    tree = ast.parse(source_text, filename=rel_path)
    violations: list[str] = []

    # 1. Raw SQL string literals referencing FROM/JOIN item_enrichments
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if _RAW_SQL_TABLE_RE.search(val) and not _RAW_SQL_SCOPE_RE.search(val):
                violations.append(
                    f"{rel_path}:{node.lineno}: raw SQL references item_enrichments without "
                    "is_current or trial_id filter"
                )

    # 2. ORM AST queries referencing ItemEnrichment checked PER STATEMENT (EV-12)
    _query_builders = {"select", "update", "delete", "insert"}

    def _walk_statements(body: list[ast.stmt]) -> list[ast.stmt]:
        stmts: list[ast.stmt] = []
        for s in body:
            stmts.append(s)
            for field_name in ("body", "orelse", "finalbody"):
                nested = getattr(s, field_name, None)
                if isinstance(nested, list):
                    stmts.extend(_walk_statements(nested))
            handlers = getattr(s, "handlers", None)
            if isinstance(handlers, list):
                for h in handlers:
                    stmts.extend(_walk_statements(h.body))
        return stmts

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if (rel_path, node.name) in _ORM_ALLOWLIST:
            continue

        for stmt in _walk_statements(node.body):
            # Only inspect direct expressions of this statement (not nested blocks' child stmts)
            if isinstance(
                stmt,
                (
                    ast.If,
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.With,
                    ast.AsyncWith,
                    ast.Try,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                ),
            ):
                continue
            has_query_builder = False
            has_ie_in_call = False
            has_scope_attr = False
            for child in ast.walk(stmt):
                if isinstance(child, ast.Call):
                    fn = child.func
                    if (isinstance(fn, ast.Attribute) and fn.attr in _query_builders) or (
                        isinstance(fn, ast.Name) and fn.id in _query_builders
                    ):
                        has_query_builder = True
                    for sub in ast.walk(child):
                        if isinstance(sub, ast.Name) and sub.id == "ItemEnrichment":
                            has_ie_in_call = True
                if isinstance(child, ast.Attribute) and child.attr in ("is_current", "trial_id"):
                    has_scope_attr = True
                if isinstance(child, ast.keyword) and child.arg in ("is_current", "trial_id"):
                    has_scope_attr = True
            if has_query_builder and has_ie_in_call and not has_scope_attr:
                violations.append(
                    f"{rel_path}:{stmt.lineno} ({node.name}): ORM references ItemEnrichment "
                    "without is_current or trial_id scope"
                )

    return violations


def test_d10_all_backend_item_enrichments_queries_are_scoped() -> None:
    """1l-T08: Every ORM & raw-SQL query against item_enrichments scopes is_current or trial_id."""
    all_violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT).as_posix()
        text = py_file.read_text(encoding="utf-8")
        if "ItemEnrichment" not in text and "item_enrichments" not in text:
            continue
        all_violations.extend(find_unscoped_item_enrichment_sites(text, rel))
    assert not all_violations, "Unscoped item_enrichments query sites found:\n" + "\n".join(
        all_violations
    )


def test_d10_negative_raw_sql_fixture_is_rejected() -> None:
    """1l-T08 (ME-04): Prove static guard catches an unscoped raw-SQL SELECT on item_enrichments."""
    bad_raw_sql_module = '''
import sqlalchemy as sa

BAD_SQL = sa.text("""
    SELECT model_name, COUNT(*)
    FROM item_enrichments
    WHERE created_at >= :since
    GROUP BY model_name
""")
'''
    violations = find_unscoped_item_enrichment_sites(bad_raw_sql_module, "synthetic/bad_sql.py")
    assert len(violations) == 1
    assert "raw SQL references item_enrichments without is_current or trial_id" in violations[0]


def test_d10_negative_orm_fixture_is_rejected() -> None:
    """1l-T08 + EV-12: Guard catches an unscoped ORM query even alongside a scoped one."""
    bad_orm_module = """
import sqlalchemy as sa
from smartrss.db.models import ItemEnrichment

async def leaky_query(session, item_id):
    ok = await session.execute(
        sa.select(ItemEnrichment).where(
            ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
        )
    )
    bad = await session.execute(
        sa.select(ItemEnrichment).where(ItemEnrichment.item_id == item_id)
    )
    return ok, bad
"""
    violations = find_unscoped_item_enrichment_sites(bad_orm_module, "synthetic/bad_orm.py")
    assert len(violations) == 1
    assert "ORM references ItemEnrichment without is_current or trial_id" in violations[0]
