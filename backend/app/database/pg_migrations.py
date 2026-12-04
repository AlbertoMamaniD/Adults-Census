import logging
from pathlib import Path
from typing import Dict, Set

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger("pg_migrations")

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


def _inspect_pg_schema_gaps(conn) -> Dict[str, Set[str]]:
    """Inspecciona information_schema en PostgreSQL y retorna columnas faltantes o NOT NULL heredadas."""
    rows = conn.execute(
        text(
            """
            SELECT table_name, column_name, is_nullable
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name IN ('predictions', 'training_datasets')
            """
        )
    ).fetchall()

    present: Dict[str, Dict[str, str]] = {"predictions": {}, "training_datasets": {}}
    for tbl, col, nullable in rows:
        if tbl in present:
            present[tbl][col] = nullable

    gaps: Dict[str, Set[str]] = {}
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

    if present["training_datasets"]:
        missing_td = REQUIRED_TRAINING_DATASETS_COLS - set(present["training_datasets"].keys())
        if missing_td:
            gaps["training_datasets_missing"] = missing_td

    return gaps


def ensure_postgres_schema_migrated(engine: Engine, repo_root: Path) -> None:
    """
    Verifica en el arranque de PostgreSQL que existan todas las columnas y nulabilidades
    introducidas por la migración de Evaluación Final (Qodo PR #7 Finding #1).
    Si faltan columnas en una instancia existente, intenta aplicar de forma idempotente
    `db/migration_evaluacion_final.sql` bajo advisory lock; si no puede aplicarse (ej. sin
    permisos DDL), aborta el arranque con un RuntimeError claro indicando la migración requerida.
    """
    if engine.dialect.name != "postgresql":
        return

    with engine.connect() as conn:
        gaps = _inspect_pg_schema_gaps(conn)
        if not gaps:
            return

    migration_path = repo_root / "db" / "migration_evaluacion_final.sql"
    logger.warning(
        "Esquema PostgreSQL desactualizado detectado en arranque (%s). "
        "Intentando aplicar migración idempotente '%s'...",
        {k: sorted(v) for k, v in gaps.items()},
        migration_path.name,
    )

    if migration_path.exists():
        sql_script = migration_path.read_text(encoding="utf-8")
        try:
            with engine.begin() as conn:
                conn.execute(text("SELECT pg_advisory_xact_lock(742197)"))
                # Ejecutar el script completo (incluyendo bloques DO $$ ... $$) con el cursor nativo psycopg2
                raw_conn = conn.connection
                with raw_conn.cursor() as cur:
                    cur.execute(sql_script)
            logger.info("Migración idempotente de PostgreSQL aplicada exitosamente en arranque.")
        except Exception as mig_err:
            logger.exception("No se pudo aplicar automáticamente %s: %s", migration_path.name, mig_err)

    with engine.connect() as conn:
        remaining_gaps = _inspect_pg_schema_gaps(conn)

    if remaining_gaps:
        detail = ", ".join(f"{k}={sorted(v)}" for k, v in sorted(remaining_gaps.items()))
        raise RuntimeError(
            "Migración PostgreSQL requerida antes de iniciar el servicio: "
            f"aplique 'db/migration_evaluacion_final.sql'. Diferencias pendientes: {detail}"
        )
