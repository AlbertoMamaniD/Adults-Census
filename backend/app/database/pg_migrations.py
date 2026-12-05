import logging
from pathlib import Path
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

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

# Índices base garantizados por db/schema.sql (verificados en cada arranque)
REQUIRED_MODEL_RUNS_INDEXES: Set[str] = {
    "uq_model_runs_single_active",
}

REQUIRED_PREDICTIONS_BASE_INDEXES: Set[str] = {
    "idx_predictions_created_at_desc",
    "idx_predictions_model_version",
    "idx_predictions_source",
    "idx_predictions_effective_validated_desc",
    "idx_predictions_input_data_gin",
}

# DDL aislado de creación de cada tabla faltante (sin índices sobre tablas heredadas preexistentes)
# para ejecutarse dentro de la misma transacción atómica antes de migration_evaluacion_final.sql y schema.sql.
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
    Inspecciona information_schema, pg_indexes, pg_class (RLS) y pg_policies en PostgreSQL y retorna:
      - Tablas requeridas ausentes (`missing_tables`)
      - Columnas faltantes en `model_runs`, `predictions` y `training_datasets`
      - Columnas IA NOT NULL heredadas en `predictions`
      - Ausencia de un índice único compatible con el `ON CONFLICT` de CSV (`predictions_missing_indexes`)
      - Ausencia de índices base de `schema.sql` (`base_indexes_missing`)
      - Tablas presentes sin Row Level Security o sin políticas RLS (`rls_disabled_tables`, `rls_missing_policies`)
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
    present_tables = {t for t in REQUIRED_TABLES if present[t]}
    missing_tables = set(REQUIRED_TABLES) - present_tables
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

    if present["training_datasets"]:
        missing_td = REQUIRED_TRAINING_DATASETS_COLS - set(present["training_datasets"].keys())
        if missing_td:
            gaps["training_datasets_missing"] = missing_td

    # Inspección de índices en tablas presentes (índice único CSV + índices base de schema.sql)
    if present["model_runs"] or present["predictions"]:
        idx_rows = conn.execute(
            text(
                """
                SELECT tablename, indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename IN ('model_runs', 'predictions')
                """
            )
        ).fetchall()

        idx_names_by_table: Dict[str, Set[str]] = {"model_runs": set(), "predictions": set()}
        pred_index_defs: List[str] = []
        for row in idx_rows:
            if len(row) >= 3:
                tbl, idx_name, idx_def = row[0], row[1], row[2]
                if tbl in idx_names_by_table:
                    idx_names_by_table[tbl].add(idx_name)
                if tbl == "predictions":
                    pred_index_defs.append(idx_def)

        missing_base_indexes: Set[str] = set()
        if present["model_runs"]:
            missing_base_indexes |= REQUIRED_MODEL_RUNS_INDEXES - idx_names_by_table["model_runs"]
        if present["predictions"]:
            missing_base_indexes |= REQUIRED_PREDICTIONS_BASE_INDEXES - idx_names_by_table["predictions"]
            if not _has_csv_row_hash_unique_index(pred_index_defs):
                gaps["predictions_missing_indexes"] = {"uq_predictions_csv_row_hash"}

        if missing_base_indexes:
            gaps["base_indexes_missing"] = missing_base_indexes

    # Inspección de Row Level Security y políticas en tablas presentes (establecidas por schema.sql)
    if present_tables:
        rls_rows = conn.execute(
            text(
                """
                SELECT c.relname, c.relrowsecurity
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname IN ('model_runs', 'predictions', 'training_datasets')
                """
            )
        ).fetchall()
        rls_enabled = {row[0]: bool(row[1]) for row in rls_rows if len(row) >= 2}
        rls_disabled = {t for t in present_tables if not rls_enabled.get(t, False)}
        if rls_disabled:
            gaps["rls_disabled_tables"] = rls_disabled

        pol_rows = conn.execute(
            text(
                """
                SELECT tablename, policyname
                FROM pg_policies
                WHERE schemaname = current_schema()
                  AND tablename IN ('model_runs', 'predictions', 'training_datasets')
                """
            )
        ).fetchall()
        tables_with_policy = {row[0] for row in pol_rows if len(row) >= 1}
        missing_policies = present_tables - tables_with_policy
        if missing_policies:
            gaps["rls_missing_policies"] = missing_policies

    return gaps


def _execute_pg_sql_scripts(engine: Engine, labeled_scripts: List[Tuple[str, str]]) -> None:
    """
    Ejecuta una secuencia ordenada de scripts SQL PostgreSQL dentro de UNA ÚNICA transacción
    atómica bajo `pg_advisory_xact_lock(742197)`.
    Si cualquier script falla (incluyendo el replay final de `schema.sql`), PostgreSQL revierte
    toda la transacción completa para impedir estados parcialmente migrados entre reinicios.
    """
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(742197)"))
        raw_conn = conn.connection
        with raw_conn.cursor() as cur:
            for label, sql_script in labeled_scripts:
                logger.info("Ejecutando paso atómico PostgreSQL: %s...", label)
                cur.execute(sql_script)


def ensure_postgres_schema_migrated(engine: Engine, repo_root: Path) -> None:
    """
    Verifica en el arranque de PostgreSQL que existan todos los objetos requeridos:
      1. Las 3 tablas requeridas (`model_runs`, `predictions`, `training_datasets`) y sus columnas.
      2. Las nulabilidades y el índice único parcial CSV (`uq_predictions_csv_row_hash`) de Evaluación Final.
      3. Los índices base (`uq_model_runs_single_active`, GIN, ordenamiento) y Row Level Security + políticas
         establecidos por `db/schema.sql`.

    Todos los scripts necesarios se ejecutan en UNA ÚNICA transacción atómica bajo advisory lock
    para que un fallo en cualquier paso (o en un reinicio posterior) nunca acepte un esquema incompleto.
    """
    if engine.dialect.name != "postgresql":
        return

    with engine.connect() as conn:
        gaps = _inspect_pg_schema_gaps(conn)
        if not gaps:
            return

    schema_path = repo_root / "db" / "schema.sql"
    migration_path = repo_root / "db" / "migration_evaluacion_final.sql"

    logger.warning(
        "Esquema PostgreSQL incompleto o desactualizado detectado en arranque (%s).",
        {k: sorted(v) for k, v in gaps.items()},
    )

    missing_tables = gaps.get("missing_tables", set())
    needs_eval_migration = any(
        k in gaps
        for k in (
            "predictions_missing",
            "predictions_not_null",
            "predictions_missing_indexes",
            "training_datasets_missing",
        )
    )
    needs_base_schema = bool(missing_tables) or any(
        k in gaps
        for k in (
            "base_indexes_missing",
            "rls_disabled_tables",
            "rls_missing_policies",
        )
    )

    scripts_to_run: List[Tuple[str, str]] = []

    if missing_tables == set(REQUIRED_TABLES):
        # Instalación completamente fresca: aplicar schema.sql completo
        if not schema_path.exists():
            raise FileNotFoundError(
                f"No se encontró el script de inicialización requerido '{schema_path}' "
                f"para crear las tablas faltantes: {sorted(missing_tables)}."
            )
        scripts_to_run.append((schema_path.name, schema_path.read_text(encoding="utf-8")))
    else:
        # 1. Instalación parcial: crear primero SOLO las tablas ausentes (sin índices sobre tablas heredadas)
        if missing_tables:
            ddl_blocks = [
                _MISSING_TABLE_CREATE_DDL[t]
                for t in REQUIRED_TABLES
                if t in missing_tables
            ]
            scripts_to_run.append((f"create_missing_tables({','.join(sorted(missing_tables))})", "\n".join(ddl_blocks)))

        # 2. Aplicar migración de Evaluación Final sobre las tablas existentes antes del replay de schema.sql
        if needs_eval_migration or missing_tables:
            if not migration_path.exists():
                raise FileNotFoundError(
                    f"No se encontró el script de migración requerido '{migration_path}' "
                    f"para resolver: {sorted(gaps.keys())}."
                )
            scripts_to_run.append((migration_path.name, migration_path.read_text(encoding="utf-8")))

        # 3. Aplicar schema.sql para garantizar índices base (GIN, single-active) y políticas RLS
        if needs_base_schema:
            if not schema_path.exists():
                raise FileNotFoundError(
                    f"No se encontró el script base '{schema_path}' "
                    f"para completar índices base y políticas RLS: {sorted(gaps.keys())}."
                )
            scripts_to_run.append((schema_path.name, schema_path.read_text(encoding="utf-8")))

    last_mig_err: Optional[Exception] = None
    if scripts_to_run:
        try:
            _execute_pg_sql_scripts(engine, scripts_to_run)
            logger.info(
                "Secuencia atómica de esquema PostgreSQL completada (%s).",
                " -> ".join(lbl for lbl, _ in scripts_to_run),
            )
        except Exception as mig_err:
            last_mig_err = mig_err
            logger.exception(
                "Error en transacción atómica de migración PostgreSQL (%s): %s",
                " -> ".join(lbl for lbl, _ in scripts_to_run),
                mig_err,
            )

    with engine.connect() as conn:
        remaining_gaps = _inspect_pg_schema_gaps(conn)

    if remaining_gaps:
        detail = ", ".join(f"{k}={sorted(v)}" for k, v in sorted(remaining_gaps.items()))
        unmigratable_mr = remaining_gaps.get("model_runs_missing", set())
        unmigratable_pred = remaining_gaps.get("predictions_missing", set()) - AUTO_MIGRATABLE_PREDICTIONS_COLS
        unmigratable_td = remaining_gaps.get("training_datasets_missing", set()) - AUTO_MIGRATABLE_TRAINING_DATASETS_COLS

        if "missing_tables" in remaining_gaps or any(
            k in remaining_gaps for k in ("base_indexes_missing", "rls_disabled_tables", "rls_missing_policies")
        ):
            remedy = "aplique 'db/schema.sql' (y 'db/migration_evaluacion_final.sql' si ya tenía datos heredados) con un rol con permisos DDL"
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

    # Si la transacción falló por cualquier motivo no reflejado en remaining_gaps, abortar igual preservando causa
    if last_mig_err is not None:
        raise RuntimeError(
            "La transacción de verificación/migración PostgreSQL falló inesperadamente; "
            "verifique 'db/schema.sql' y 'db/migration_evaluacion_final.sql' antes de iniciar."
        ) from last_mig_err
