import logging
from pathlib import Path
import re
from typing import Dict, Iterable, List, Optional, Set

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger("pg_migrations")

REQUIRED_TABLES = ("model_runs", "predictions", "training_datasets")

REQUIRED_MODEL_RUNS_COLS: Set[str] = {
    "id",
    "model_version",
    "model_name",
    "trained_at",
    "threshold",
    "metrics",
    "parameters",
    "is_active",
    "created_at",
}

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

# DDL aislado de creación de cada tabla faltante (sin índices sobre tablas heredadas preexistentes)
# para que una instalación parcial (ej. predictions heredada sin `source` + training_datasets ausente)
# pueda crear primero las tablas faltantes, luego migrar columnas con migration_evaluacion_final.sql
# y finalmente aplicar los índices/políticas de schema.sql sin rollbacks cruzados.
_MISSING_TABLE_CREATE_DDL: Dict[str, str] = {
    "model_runs": """
CREATE TABLE IF NOT EXISTS model_runs (
    id SERIAL PRIMARY KEY,
    model_version VARCHAR(40) NOT NULL UNIQUE,
    model_name VARCHAR(100) NOT NULL,
    trained_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    threshold DOUBLE PRECISION NOT NULL CHECK (threshold >= 0.0 AND threshold <= 1.0),
    metrics JSONB NOT NULL,
    parameters JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
""",
    "predictions": """
CREATE TABLE IF NOT EXISTS predictions (
    id SERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    model_version VARCHAR(40) NULL,
    input_data JSONB NOT NULL,
    predicted_class VARCHAR(10) NULL CHECK (predicted_class IS NULL OR predicted_class IN ('>50K', '<=50K')),
    actual_class VARCHAR(10) NULL CHECK (actual_class IS NULL OR actual_class IN ('>50K', '<=50K')),
    actual_income_usd DOUBLE PRECISION NULL CHECK (actual_income_usd IS NULL OR actual_income_usd >= 0.0),
    validated_at TIMESTAMPTZ NULL,
    probability DOUBLE PRECISION NULL CHECK (probability IS NULL OR (probability >= 0.0 AND probability <= 1.0)),
    latency_ms DOUBLE PRECISION NULL CHECK (latency_ms IS NULL OR latency_ms >= 0.0),
    source VARCHAR(20) NOT NULL DEFAULT 'prediction' CHECK (source IN ('prediction', 'csv_upload')),
    row_hash VARCHAR(64) NULL,
    CONSTRAINT fk_predictions_model_version
        FOREIGN KEY (model_version)
        REFERENCES model_runs (model_version)
        ON UPDATE CASCADE
        ON DELETE RESTRICT
);
""",
    "training_datasets": """
CREATE TABLE IF NOT EXISTS training_datasets (
    id SERIAL PRIMARY KEY,
    filename VARCHAR(255) NOT NULL,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    row_count INTEGER NOT NULL CHECK (row_count >= 0),
    total_rows INTEGER NOT NULL DEFAULT 0 CHECK (total_rows >= 0),
    inserted_rows INTEGER NOT NULL DEFAULT 0 CHECK (inserted_rows >= 0),
    duplicate_rows INTEGER NOT NULL DEFAULT 0 CHECK (duplicate_rows >= 0),
    invalid_rows INTEGER NOT NULL DEFAULT 0 CHECK (invalid_rows >= 0),
    file_size_bytes BIGINT,
    status VARCHAR(50) NOT NULL DEFAULT 'processed' CHECK (status IN ('uploaded', 'processing', 'processed', 'error')),
    notes TEXT
);
""",
}

# Coincide con un índice UNIQUE btree (o implícito) cuya única clave sea (row_hash), con o sin WHERE
_UNIQUE_ROW_HASH_DEF_RE = re.compile(
    r"""^create\s+unique\s+index\s+\S+\s+on\s+\S+\s+(?:using\s+btree\s+)?\(\s*"?row_hash"?\s*\)(?:\s+where\s+(?P<where>.+))?$""",
    re.IGNORECASE,
)

_TYPE_CAST_OPT = r"(?:\s*::\s*(?:text|character\s+varying(?:\(\d+\))?|varchar(?:\(\d+\))?))?"
_SOURCE_IDENT = rf'(?:\(\s*"?source"?\s*\)|"?source"?){_TYPE_CAST_OPT}'
_CSV_LITERAL = rf"(?:\(\s*'csv_upload'\s*\)|'csv_upload'){_TYPE_CAST_OPT}"

_ATOM_SOURCE_CSV_RE = re.compile(
    rf"^(?:{_SOURCE_IDENT}\s*=\s*{_CSV_LITERAL}|{_CSV_LITERAL}\s*=\s*{_SOURCE_IDENT})$",
    re.IGNORECASE,
)
_ATOM_ROW_HASH_NOT_NULL_RE = re.compile(
    r'^(?:\(\s*"?row_hash"?\s*\)|"?row_hash"?)\s+is\s+not\s+null$',
    re.IGNORECASE,
)


def _strip_outer_parens(expr: str) -> str:
    """Elimina paréntesis exteriores balanceados que envuelven toda la expresión."""
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        in_quote = False
        wraps_all = True
        for i, ch in enumerate(s):
            if ch == "'":
                in_quote = not in_quote
            elif not in_quote:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i < len(s) - 1:
                        wraps_all = False
                        break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _extract_and_atoms(expr: str) -> Optional[List[str]]:
    """
    Descompone una conjunción SQL (`a AND b AND ...`) en sus átomos individuales.
    Retorna None si detecta operadores top-level incompatibles (como `OR`) o paréntesis desbalanceados.
    """
    s = _strip_outer_parens(expr)
    if not s:
        return None

    parts: List[str] = []
    depth = 0
    in_quote = False
    start = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "'":
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return None
            elif depth == 0:
                # Detectar operador lógico AND / OR a nivel superior
                rem = s[i:]
                if re.match(r"^(?:and)\b", rem, re.IGNORECASE) and (i == 0 or not s[i - 1].isalnum()):
                    parts.append(s[start:i].strip())
                    i += 3
                    start = i
                    continue
                if re.match(r"^(?:or)\b", rem, re.IGNORECASE) and (i == 0 or not s[i - 1].isalnum()):
                    return None
        i += 1

    if depth != 0 or in_quote:
        return None

    parts.append(s[start:].strip())
    if len(parts) == 1:
        return [_strip_outer_parens(parts[0])]

    atoms: List[str] = []
    for p in parts:
        sub = _extract_and_atoms(p)
        if sub is None:
            return None
        atoms.extend(sub)
    return atoms


def _has_csv_row_hash_unique_index(index_defs: Iterable[str]) -> bool:
    """
    Verifica de forma estricta que exista un índice UNIQUE btree sobre predictions(row_hash)
    cuyo predicado sea compatible (implicado) por:
      `ON CONFLICT (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL DO NOTHING`.

    Acepta únicamente:
      - Índice UNIQUE no parcial sobre `(row_hash)`
      - Índice UNIQUE parcial sobre `(row_hash)` cuyos conjuntivos `AND` pertenezcan exclusivamente
        al conjunto `{source = 'csv_upload', row_hash IS NOT NULL}` (sin condiciones adicionales
        más restrictivas como `actual_class = '>50K'` ni disyunciones `OR`).
    """
    for raw_def in index_defs:
        if not raw_def:
            continue
        norm = " ".join(str(raw_def).split())
        match = _UNIQUE_ROW_HASH_DEF_RE.match(norm)
        if not match:
            continue

        where_expr = match.group("where")
        if where_expr is None:
            # Índice UNIQUE completo sobre (row_hash): siempre inferible por el ON CONFLICT parcial
            return True

        atoms = _extract_and_atoms(where_expr)
        if not atoms:
            continue

        if all(
            _ATOM_SOURCE_CSV_RE.fullmatch(atom) or _ATOM_ROW_HASH_NOT_NULL_RE.fullmatch(atom)
            for atom in atoms
        ):
            return True
    return False


def _inspect_pg_schema_gaps(conn) -> Dict[str, Set[str]]:
    """
    Inspecciona information_schema y pg_indexes en PostgreSQL y retorna:
      - Tablas requeridas ausentes (`missing_tables`)
      - Columnas faltantes en `model_runs`, `predictions` y `training_datasets`
      - Columnas IA NOT NULL heredadas en `predictions`
      - Ausencia de un índice único compatible con el `ON CONFLICT` de ingesta CSV (`uq_predictions_csv_row_hash`)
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

    if present["model_runs"]:
        missing_mr = REQUIRED_MODEL_RUNS_COLS - set(present["model_runs"].keys())
        if missing_mr:
            gaps["model_runs_missing"] = missing_mr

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
      2. Todas las columnas requeridas en `model_runs`, `predictions` y `training_datasets`,
         además de las nulabilidades introducidas por la migración de Evaluación Final.
      3. Un índice único parcial compatible sobre `predictions(row_hash)` para `ON CONFLICT` en CSV.

    Orden seguro ante instalaciones frescas o parciales:
      - Si faltan TODAS las tablas, ejecuta directamente `db/schema.sql`.
      - Si faltan solo ALGUNAS tablas (instalación parcial), crea primero únicamente las tablas
        ausentes (sin índices sobre tablas heredadas), luego ejecuta `db/migration_evaluacion_final.sql`
        para añadir columnas/índices sobre las tablas existentes, y por último aplica `db/schema.sql`
        para completar índices base y políticas RLS sin rollbacks cruzados.
      - Propaga errores inesperados de inspección o I/O de archivos SQL y aborta el arranque
        con un `RuntimeError` accionable si persisten diferencias.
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
    had_missing_tables = "missing_tables" in gaps
    created_partial_tables = False

    logger.warning(
        "Esquema PostgreSQL incompleto o desactualizado detectado en arranque (%s).",
        {k: sorted(v) for k, v in gaps.items()},
    )

    # Paso A: Si faltan tablas requeridas
    if had_missing_tables:
        missing_tables = gaps["missing_tables"]
        if missing_tables == set(REQUIRED_TABLES):
            # Instalación completamente fresca: aplicar schema.sql completo de una vez
            if not schema_path.exists():
                raise FileNotFoundError(
                    f"No se encontró el script de inicialización requerido '{schema_path}' "
                    f"para crear las tablas faltantes: {sorted(missing_tables)}."
                )
            schema_sql = schema_path.read_text(encoding="utf-8")
            try:
                logger.warning("Aplicando inicialización completa '%s'...", schema_path.name)
                _execute_pg_sql_script(engine, schema_sql)
                logger.info("Script base '%s' aplicado exitosamente en arranque.", schema_path.name)
            except Exception as schema_err:
                last_mig_err = schema_err
                logger.exception("No se pudo aplicar automáticamente %s: %s", schema_path.name, schema_err)
        else:
            # Instalación parcial: crear SOLO las tablas ausentes antes de migrar tablas heredadas
            ddl_blocks = [
                _MISSING_TABLE_CREATE_DDL[t]
                for t in REQUIRED_TABLES
                if t in missing_tables
            ]
            partial_tables_sql = "\n".join(ddl_blocks)
            try:
                logger.warning(
                    "Creando tablas faltantes en instalación parcial: %s...",
                    sorted(missing_tables),
                )
                _execute_pg_sql_script(engine, partial_tables_sql)
                created_partial_tables = True
                logger.info("Tablas faltantes creadas exitosamente: %s.", sorted(missing_tables))
            except Exception as partial_err:
                last_mig_err = partial_err
                logger.exception("No se pudieron crear las tablas faltantes %s: %s", sorted(missing_tables), partial_err)

        with engine.connect() as conn:
            gaps = _inspect_pg_schema_gaps(conn)
            if not gaps and not created_partial_tables:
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

    # Paso C: En instalaciones parciales donde se crearon tablas nuevas y ya se migraron las heredadas,
    # ejecutar schema.sql al final para garantizar índices base (GIN, single-active) y políticas RLS.
    # Cualquier fallo en esta fase debe abortar el arranque preservando la excepción original, aunque
    # las columnas y el índice CSV ya existan (Qodo PR #7 Follow-up #1).
    if created_partial_tables:
        if not schema_path.exists():
            raise FileNotFoundError(
                f"No se encontró el script base '{schema_path}' para completar índices y políticas RLS "
                "tras crear tablas faltantes en una instalación parcial."
            )
        schema_sql = schema_path.read_text(encoding="utf-8")
        try:
            logger.info("Completando índices base y políticas RLS con '%s'...", schema_path.name)
            _execute_pg_sql_script(engine, schema_sql)
        except Exception as post_schema_err:
            logger.exception("No se pudo completar %s tras migración parcial: %s", schema_path.name, post_schema_err)
            raise RuntimeError(
                f"Error al completar la aplicación final de 'db/{schema_path.name}' tras migración parcial; "
                "índices base o políticas RLS podrían quedar ausentes. "
                f"Aplique 'db/{schema_path.name}' manualmente antes de iniciar."
            ) from post_schema_err

    with engine.connect() as conn:
        remaining_gaps = _inspect_pg_schema_gaps(conn)

    if remaining_gaps:
        detail = ", ".join(f"{k}={sorted(v)}" for k, v in sorted(remaining_gaps.items()))
        unmigratable_mr = remaining_gaps.get("model_runs_missing", set())
        unmigratable_pred = remaining_gaps.get("predictions_missing", set()) - AUTO_MIGRATABLE_PREDICTIONS_COLS
        unmigratable_td = remaining_gaps.get("training_datasets_missing", set()) - AUTO_MIGRATABLE_TRAINING_DATASETS_COLS

        if "missing_tables" in remaining_gaps:
            remedy = "aplique 'db/schema.sql' (y luego 'db/migration_evaluacion_final.sql' si ya tenía datos heredados)"
        elif unmigratable_mr or unmigratable_pred or unmigratable_td:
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
