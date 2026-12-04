import logging
from pathlib import Path
import re
from typing import Dict, Iterable, Optional, Set

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger("pg_migrations")

REQUIRED_TABLES = ("model_runs", "predictions", "training_datasets")

REQUIRED_PREDICTIONS_COLS: Set[str] = {
    "id",
    "created_at",
    "model_version",
    "input_data",
    "predicted_class",
    "actual_class",
    "actual_income_usd",
    "validated_at",
    "probability",
    "latency_ms",
    "source",
    "row_hash",
}

REQUIRED_TRAINING_DATASETS_COLS: Set[str] = {
    "id",
    "filename",
    "uploaded_at",
    "row_count",
    "total_rows",
    "inserted_rows",
    "duplicate_rows",
    "invalid_rows",
    "status",
}

NULLABLE_AI_COLS: Set[str] = {
    "model_version",
    "predicted_class",
    "probability",
    "latency_ms",
}

# Columnas manejadas directamente por db/migration_evaluacion_final.sql sobre tablas existentes
AUTO_MIGRATABLE_PREDICTIONS_COLS: Set[str] = {
    "model_version",
    "predicted_class",
    "probability",
    "latency_ms",
    "actual_class",
    "actual_income_usd",
    "validated_at",
    "source",
    "row_hash",
}

AUTO_MIGRATABLE_TRAINING_DATASETS_COLS: Set[str] = {
    "total_rows",
    "inserted_rows",
    "duplicate_rows",
    "invalid_rows",
}

_CSV_UNIQUE_INDEX_KEY_RE = re.compile(r'\(\s*"?row_hash"?\s*\)\s+where\b', re.IGNORECASE)
_CSV_PRED_SOURCE_RE = re.compile(
    r"""(?:"?source"?(?:\s*::[a-z0-9_ ]+)?\s*=\s*'csv_upload'(?:\s*::[a-z0-9_ ]+)?)""",
    re.IGNORECASE,
)
_CSV_PRED_HASH_RE = re.compile(r'"?row_hash"?\s+is\s+not\s+null', re.IGNORECASE)


def _has_csv_row_hash_unique_index(index_defs: Iterable[str]) -> bool:
    """
    Comprueba que exista un índice UNIQUE parcial sobre predictions(row_hash)
    con predicado `source = 'csv_upload' AND row_hash IS NOT NULL` compatible
    con `ON CONFLICT (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL DO NOTHING`.
    """
    for raw_def in index_defs:
        if not raw_def:
            continue
        norm = " ".join(str(raw_def).split())
        lower = norm.lower()
        if "create unique index " not in lower:
            continue
        key_match = _CSV_UNIQUE_INDEX_KEY_RE.search(norm)
        if not key_match:
            continue
        where_clause = norm[key_match.end():]
        # Normalizar paréntesis envolventes que PostgreSQL agrega en pg_get_indexdef()
        where_flat = where_clause.replace("(", " ").replace(")", " ")
        where_flat = " ".join(where_flat.split())
        if _CSV_PRED_SOURCE_RE.search(where_flat) and _CSV_PRED_HASH_RE.search(where_flat):
            return True
    return False


def _inspect_pg_schema_gaps(conn) -> Dict[str, Set[str]]:
    """
    Inspecciona information_schema y pg_indexes en PostgreSQL y retorna:
      - Tablas requeridas ausentes (`missing_tables`)
      - Columnas faltantes o NOT NULL heredadas en `predictions` y `training_datasets`
      - Ausencia del índice único parcial `uq_predictions_csv_row_hash` requerido por la ingesta CSV
    """
    rows = conn.execute(
        text(
            """
            SELECT table_name, column_name, is_nullable
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name IN ('model_runs', 'predictions', 'training_datasets')
            """
        )
    ).fetchall()

    present: Dict[str, Dict[str, str]] = {t: {} for t in REQUIRED_TABLES}
    for tbl, col, nullable in rows:
        if tbl in present:
            present[tbl][col] = nullable

    gaps: Dict[str, Set[str]] = {}
    missing_tables = {t for t in REQUIRED_TABLES if not present[t]}
    if missing_tables:
        gaps["missing_tables"] = missing_tables

    if present["predictions"]:
        missing_pred = REQUIRED_PREDICTIONS_COLS - set(present["predictions"].keys())
        strict_ai = {
            c for c in NULLABLE_AI_COLS
            if c in present["predictions"] and present["predictions"][c] == "NO"
        }
        if missing_pred:
            gaps["predictions_missing"] = missing_pred
        if strict_ai:
            gaps["predictions_not_null"] = strict_ai

        idx_rows = conn.execute(
            text(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename = 'predictions'
                """
            )
        ).fetchall()
        index_defs = [row[1] for row in idx_rows if len(row) >= 2]
        if not _has_csv_row_hash_unique_index(index_defs):
            gaps["predictions_missing_indexes"] = {"uq_predictions_csv_row_hash"}

    if present["training_datasets"]:
        missing_td = REQUIRED_TRAINING_DATASETS_COLS - set(present["training_datasets"].keys())
        if missing_td:
            gaps["training_datasets_missing"] = missing_td

    return gaps


def _execute_pg_sql_script(engine: Engine, sql_script: str) -> None:
    """Ejecuta un script SQL PostgreSQL (incluyendo bloques DO $$ ... $$) bajo advisory lock."""
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(742197)"))
        raw_conn = conn.connection
        with raw_conn.cursor() as cur:
            cur.execute(sql_script)


def ensure_postgres_schema_migrated(engine: Engine, repo_root: Path) -> None:
    """
    Verifica en el arranque de PostgreSQL que existan:
      1. Todas las tablas requeridas (`model_runs`, `predictions`, `training_datasets`).
      2. Todas las columnas y nulabilidades introducidas por la migración de Evaluación Final.
      3. El índice único parcial `uq_predictions_csv_row_hash` requerido por `ON CONFLICT` en CSV.

    Si faltan tablas en una instalación fresca o parcial, aplica `db/schema.sql`.
    Si faltan columnas, nulabilidades o el índice único parcial, aplica `db/migration_evaluacion_final.sql`.
    Propaga errores inesperados de inspección o lectura de archivos SQL y aborta el arranque
    con un `RuntimeError` accionable si persisten diferencias tras la migración.
    """
    if engine.dialect.name != "postgresql":
        return

    with engine.connect() as conn:
        gaps = _inspect_pg_schema_gaps(conn)
        if not gaps:
            return

    schema_path = repo_root / "db" / "schema.sql"
    migration_path = repo_root / "db" / "migration_evaluacion_final.sql"
    last_mig_err: Optional[Exception] = None

    logger.warning(
        "Esquema PostgreSQL incompleto o desactualizado detectado en arranque (%s).",
        {k: sorted(v) for k, v in gaps.items()},
    )

    # Paso A: Si faltan tablas requeridas, inicializar esquema base con db/schema.sql
    if "missing_tables" in gaps:
        if not schema_path.exists():
            raise FileNotFoundError(
                f"No se encontró el script de inicialización requerido '{schema_path}' "
                f"para crear las tablas faltantes: {sorted(gaps['missing_tables'])}."
            )
        schema_sql = schema_path.read_text(encoding="utf-8")
        try:
            logger.warning("Aplicando inicialización idempotente '%s'...", schema_path.name)
            _execute_pg_sql_script(engine, schema_sql)
            logger.info("Script base '%s' aplicado exitosamente en arranque.", schema_path.name)
        except Exception as schema_err:
            last_mig_err = schema_err
            logger.exception("No se pudo aplicar automáticamente %s: %s", schema_path.name, schema_err)

        with engine.connect() as conn:
            gaps = _inspect_pg_schema_gaps(conn)
            if not gaps:
                return

    # Paso B: Si existen tablas con columnas/nulabilidades/índices faltantes, aplicar migración de Evaluación Final
    needs_eval_migration = any(
        k in gaps
        for k in (
            "predictions_missing",
            "predictions_not_null",
            "predictions_missing_indexes",
            "training_datasets_missing",
        )
    )
    if needs_eval_migration:
        if not migration_path.exists():
            raise FileNotFoundError(
                f"No se encontró el script de migración requerido '{migration_path}' "
                f"para resolver: {sorted(gaps.keys())}."
            )
        migration_sql = migration_path.read_text(encoding="utf-8")
        try:
            logger.warning("Aplicando migración idempotente '%s'...", migration_path.name)
            _execute_pg_sql_script(engine, migration_sql)
            logger.info("Migración idempotente '%s' aplicada exitosamente en arranque.", migration_path.name)
        except Exception as mig_err:
            last_mig_err = mig_err
            logger.exception("No se pudo aplicar automáticamente %s: %s", migration_path.name, mig_err)

    with engine.connect() as conn:
        remaining_gaps = _inspect_pg_schema_gaps(conn)

    if remaining_gaps:
        detail = ", ".join(f"{k}={sorted(v)}" for k, v in sorted(remaining_gaps.items()))
        unmigratable_pred = remaining_gaps.get("predictions_missing", set()) - AUTO_MIGRATABLE_PREDICTIONS_COLS
        unmigratable_td = remaining_gaps.get("training_datasets_missing", set()) - AUTO_MIGRATABLE_TRAINING_DATASETS_COLS

        if "missing_tables" in remaining_gaps:
            remedy = "aplique 'db/schema.sql' (y luego 'db/migration_evaluacion_final.sql' si ya tenía datos heredados)"
        elif unmigratable_pred or unmigratable_td:
            remedy = (
                "esquema heredado incompatible con auto-migración (faltan columnas base críticas); "
                "reconcilie manualmente las columnas faltantes contra 'db/schema.sql' antes de iniciar"
            )
        else:
            remedy = "aplique 'db/migration_evaluacion_final.sql' con un rol que tenga permisos DDL"

        msg = (
            f"Migración PostgreSQL requerida antes de iniciar el servicio: {remedy}. "
            f"Diferencias pendientes: {detail}"
        )
        if last_mig_err is not None:
            raise RuntimeError(msg) from last_mig_err
        raise RuntimeError(msg)
