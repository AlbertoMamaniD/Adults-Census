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

# Nombres canónicos de índices y políticas declarados en db/schema.sql
EXPECTED_SERVICE_POLICIES: Dict[str, str] = {
    "model_runs": "service_access_model_runs",
    "predictions": "service_access_predictions",
    "training_datasets": "service_access_training_datasets",
}

CANONICAL_INDEX_OWNERS: Dict[str, str] = {
    "uq_model_runs_single_active": "model_runs",
    "idx_model_runs_is_active": "model_runs",
    "idx_predictions_created_at_desc": "predictions",
    "idx_predictions_model_version": "predictions",
    "idx_predictions_source": "predictions",
    "idx_predictions_actual_class_not_null": "predictions",
    "idx_predictions_effective_validated_desc": "predictions",
    "idx_predictions_row_hash": "predictions",
    "idx_predictions_input_data_gin": "predictions",
    "uq_predictions_csv_row_hash": "predictions",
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

# Expresiones regulares para validar definiciones reales de índices (no solo nombres)
_INDEX_HEADER_RE = re.compile(
    r"""^create\s+(?P<unique>unique\s+)?index\s+\S+\s+on\s+\S+\s+(?:using\s+(?P<method>[a-z0-9_]+)\s+)?\((?P<keys>.+?)\)(?:\s+where\s+(?P<where>.+))?$""",
    re.IGNORECASE,
)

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
_IS_ACTIVE_TRUE_RE = re.compile(
    r'^(?:\(\s*"?is_active"?\s*\)|"?is_active"?)(?:\s*(?:=\s*true|is\s+true))?$',
    re.IGNORECASE,
)
_ACTUAL_CLASS_NOT_NULL_RE = re.compile(
    r'^(?:\(\s*"?actual_class"?\s*\)|"?actual_class"?)\s+is\s+not\s+null$',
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


def _normalize_sql_expr(expr: Optional[str]) -> str:
    if expr is None:
        return ""
    return " ".join(_strip_outer_parens(str(expr)).split()).lower()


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


def _parse_indexdef(indexdef: str) -> Optional[Tuple[bool, str, str, Optional[str]]]:
    """
    Extrae `(is_unique, method, normalized_keys, normalized_where)` de `pg_get_indexdef()`.
    """
    if not indexdef:
        return None
    norm = " ".join(str(indexdef).split())
    m = _INDEX_HEADER_RE.match(norm)
    if not m:
        return None
    is_unique = bool(m.group("unique"))
    method = (m.group("method") or "btree").lower()
    keys = " ".join(m.group("keys").replace('"', "").split()).lower()
    where = m.group("where")
    return is_unique, method, keys, where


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


def _matches_required_index(expected_name: str, is_unique_flag: bool, indexdef: str) -> bool:
    """
    Valida la definición real (unicidad estricta, método, columnas y predicado exacto) de cada
    índice requerido por `db/schema.sql`, sin confiar jamás en el nombre del índice por sí solo.
    Los índices ordinarios exigen ser NO-únicos; los índices parciales exigen su cláusula WHERE.
    """
    parsed = _parse_indexdef(indexdef)
    if not parsed:
        return False
    def_unique, method, keys, where = parsed
    is_unique = bool(is_unique_flag and def_unique)
    is_non_unique = (not is_unique_flag) and (not def_unique)
    where_norm = _normalize_sql_expr(where)

    if expected_name == "uq_model_runs_single_active":
        return (
            is_unique
            and method == "btree"
            and keys == "is_active"
            and bool(where_norm)
            and bool(_IS_ACTIVE_TRUE_RE.fullmatch(where_norm))
        )
    if expected_name == "idx_model_runs_is_active":
        return (
            is_non_unique
            and method == "btree"
            and keys == "is_active"
            and bool(where_norm)
            and bool(_IS_ACTIVE_TRUE_RE.fullmatch(where_norm))
        )
    if expected_name == "idx_predictions_created_at_desc":
        return is_non_unique and method == "btree" and keys == "created_at desc" and not where_norm
    if expected_name == "idx_predictions_model_version":
        return is_non_unique and method == "btree" and keys == "model_version" and not where_norm
    if expected_name == "idx_predictions_source":
        return is_non_unique and method == "btree" and keys == "source" and not where_norm
    if expected_name == "idx_predictions_actual_class_not_null":
        return (
            is_non_unique
            and method == "btree"
            and keys == "id"
            and bool(where_norm)
            and bool(_ACTUAL_CLASS_NOT_NULL_RE.fullmatch(where_norm))
        )
    if expected_name == "idx_predictions_effective_validated_desc":
        return (
            is_non_unique
            and method == "btree"
            and re.fullmatch(
                r"coalesce\(\s*validated_at\s*,\s*created_at\s*\)\s+desc\s*,\s*id\s+desc",
                keys,
            ) is not None
            and bool(where_norm)
            and bool(_ACTUAL_CLASS_NOT_NULL_RE.fullmatch(where_norm))
        )
    if expected_name == "idx_predictions_row_hash":
        return (
            is_non_unique
            and method == "btree"
            and keys == "row_hash"
            and bool(where_norm)
            and bool(_ATOM_ROW_HASH_NOT_NULL_RE.fullmatch(where_norm))
        )
    if expected_name == "idx_predictions_input_data_gin":
        return is_non_unique and method == "gin" and keys == "input_data" and not where_norm
    if expected_name == "uq_predictions_csv_row_hash":
        return is_unique and _has_csv_row_hash_unique_index([indexdef])
    return False


def _parse_pg_roles(raw_roles) -> Set[str]:
    if raw_roles is None:
        return set()
    if isinstance(raw_roles, (list, tuple, set)):
        return {str(r).strip().lower() for r in raw_roles if str(r).strip()}
    s = str(raw_roles).strip()
    if s.startswith("{") and s.endswith("}"):
        s = s[1:-1]
    return {part.strip().strip('"').lower() for part in s.split(",") if part.strip()}


def _is_valid_service_policy(permissive, roles, cmd, qual, with_check) -> bool:
    """
    Valida que una política RLS permita todas las operaciones del backend (`PERMISSIVE`,
    `ALL`, rol `public`, `USING (true)` y `WITH CHECK (true)`).
    """
    if str(permissive or "").strip().upper() != "PERMISSIVE":
        return False
    if str(cmd or "").strip().upper() != "ALL":
        return False
    if "public" not in _parse_pg_roles(roles):
        return False
    if _normalize_sql_expr(qual) != "true":
        return False
    if _normalize_sql_expr(with_check) != "true":
        return False
    return True


def _inspect_pg_schema_gaps(conn) -> Dict[str, Set[str]]:
    """
    Inspecciona information_schema, pg_index (validez + unicidad + definición real),
    pg_class (RLS) y pg_policies (comando, roles, USING y WITH CHECK) en PostgreSQL.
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

    # Inspección rigurosa de índices (validez, unicidad, método, columnas, predicado y colisiones de nombre en el esquema)
    canonical_names_sql = ", ".join(f"'{n}'" for n in sorted(CANONICAL_INDEX_OWNERS.keys()))
    idx_rows = conn.execute(
        text(
            f"""
            SELECT t.relname AS tablename,
                   ic.relname AS indexname,
                   i.indisunique,
                   i.indisvalid,
                   i.indisready,
                   pg_get_indexdef(i.indexrelid) AS indexdef
            FROM pg_index i
            JOIN pg_class ic ON ic.oid = i.indexrelid
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = current_schema()
              AND (
                  t.relname IN ('model_runs', 'predictions')
                  OR ic.relname IN ({canonical_names_sql})
              )
            """
        )
    ).fetchall()

    valid_by_table: Dict[str, List[Tuple[str, bool, str]]] = {"model_runs": [], "predictions": []}
    named_by_table: Dict[str, Dict[str, Tuple[bool, bool, bool, str]]] = {"model_runs": {}, "predictions": {}}
    foreign_index_owner: Dict[str, str] = {}

    for row in idx_rows:
        if len(row) < 6:
            continue
        tbl, idx_name, is_unique, is_valid, is_ready, idx_def = row[:6]
        expected_owner = CANONICAL_INDEX_OWNERS.get(idx_name)
        if expected_owner is not None and tbl != expected_owner:
            foreign_index_owner[idx_name] = str(tbl)
        if tbl not in named_by_table:
            continue
        named_by_table[tbl][idx_name] = (bool(is_unique), bool(is_valid), bool(is_ready), str(idx_def or ""))
        if bool(is_valid) and bool(is_ready):
            valid_by_table[tbl].append((idx_name, bool(is_unique), str(idx_def or "")))

    missing_base_indexes: Set[str] = set()
    incompatible_indexes: Set[str] = set()
    index_name_collisions: Set[str] = set()

    def _check_table_index(tbl: str, expected_name: str, is_csv_unique: bool = False) -> None:
        # 1. ¿Existe algún índice válido con definición compatible en esta tabla?
        has_compatible = any(
            _matches_required_index(expected_name, uq, idef)
            for _, uq, idef in valid_by_table[tbl]
        )
        # 2. Si el nombre canónico está ocupado por OTRA tabla del esquema actual, reportar colisión explícita
        if expected_name in foreign_index_owner and not has_compatible:
            index_name_collisions.add(
                f"{expected_name} (ocupado por tabla '{foreign_index_owner[expected_name]}', requerido en '{tbl}')"
            )
            return
        # 3. Si existe un índice con el MISMO NOMBRE canónico en esta tabla pero inválido o definición incompatible,
        #    marcarlo para DROP + recreación (CREATE INDEX IF NOT EXISTS no lo reemplazaría).
        if expected_name in named_by_table[tbl]:
            uq, is_v, is_r, idef = named_by_table[tbl][expected_name]
            if not (is_v and is_r and _matches_required_index(expected_name, uq, idef)):
                incompatible_indexes.add(expected_name)
                if is_csv_unique and not has_compatible:
                    gaps.setdefault("predictions_missing_indexes", set()).add(expected_name)
                elif not has_compatible:
                    missing_base_indexes.add(expected_name)
                return
        if not has_compatible:
            if is_csv_unique:
                gaps.setdefault("predictions_missing_indexes", set()).add(expected_name)
            else:
                missing_base_indexes.add(expected_name)

    if present["model_runs"]:
        for idx_name in ("uq_model_runs_single_active", "idx_model_runs_is_active"):
            _check_table_index("model_runs", idx_name)
    else:
        for idx_name in ("uq_model_runs_single_active", "idx_model_runs_is_active"):
            if idx_name in foreign_index_owner:
                index_name_collisions.add(
                    f"{idx_name} (ocupado por tabla '{foreign_index_owner[idx_name]}', requerido en 'model_runs')"
                )

    if present["predictions"]:
        for idx_name in (
            "idx_predictions_created_at_desc",
            "idx_predictions_model_version",
            "idx_predictions_source",
            "idx_predictions_actual_class_not_null",
            "idx_predictions_effective_validated_desc",
            "idx_predictions_row_hash",
            "idx_predictions_input_data_gin",
        ):
            _check_table_index("predictions", idx_name)
        _check_table_index("predictions", "uq_predictions_csv_row_hash", is_csv_unique=True)
    else:
        for idx_name, owner in CANONICAL_INDEX_OWNERS.items():
            if owner == "predictions" and idx_name in foreign_index_owner:
                index_name_collisions.add(
                    f"{idx_name} (ocupado por tabla '{foreign_index_owner[idx_name]}', requerido en 'predictions')"
                )

    if missing_base_indexes:
        gaps["base_indexes_missing"] = missing_base_indexes
    if incompatible_indexes:
        gaps["incompatible_indexes"] = incompatible_indexes
    if index_name_collisions:
        gaps["index_name_collisions"] = index_name_collisions

    # Inspección rigurosa de Row Level Security y políticas de acceso de servicio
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
                SELECT tablename, policyname, permissive, roles, cmd, qual, with_check
                FROM pg_policies
                WHERE schemaname = current_schema()
                  AND tablename IN ('model_runs', 'predictions', 'training_datasets')
                """
            )
        ).fetchall()
        policies_by_table: Dict[str, Dict[str, Tuple]] = {t: {} for t in REQUIRED_TABLES}
        for row in pol_rows:
            if len(row) >= 7 and row[0] in policies_by_table:
                policies_by_table[row[0]][row[1]] = row[2:7]

        missing_policies: Set[str] = set()
        incompatible_policies: Set[str] = set()
        for tbl in present_tables:
            expected_pol = EXPECTED_SERVICE_POLICIES[tbl]
            tbl_pols = policies_by_table[tbl]
            if expected_pol in tbl_pols:
                if not _is_valid_service_policy(*tbl_pols[expected_pol]):
                    incompatible_policies.add(tbl)
            else:
                missing_policies.add(tbl)

        if missing_policies:
            gaps["rls_missing_policies"] = missing_policies
        if incompatible_policies:
            gaps["rls_incompatible_policies"] = incompatible_policies

    return gaps


def _execute_pg_sql_scripts(engine: Engine, labeled_scripts: List[Tuple[str, str]]) -> None:
    """
    Ejecuta una secuencia ordenada de scripts SQL PostgreSQL dentro de UNA ÚNICA transacción
    atómica bajo `pg_advisory_xact_lock(742197)`.
    Si cualquier script falla, PostgreSQL revierte toda la transacción completa.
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
    Verifica en el arranque de PostgreSQL que existan y sean válidos todos los objetos requeridos:
      1. Las 3 tablas requeridas (`model_runs`, `predictions`, `training_datasets`) y sus columnas.
      2. Las nulabilidades y el índice único parcial CSV (`uq_predictions_csv_row_hash`) de Evaluación Final.
      3. Todos los índices de `db/schema.sql` validados por definición, unicidad, columnas, predicado y validez
         (incluyendo `uq_model_runs_single_active` e `idx_predictions_row_hash`).
      4. Row Level Security habilitado y política `service_access_<tabla>` (`PERMISSIVE`, `ALL`, `public`,
         `USING (true)`, `WITH CHECK (true)`) en las 3 tablas.

    Si existen índices o políticas con el mismo nombre pero definición incompatible, los reemplaza
    atómicamente dentro de la misma transacción única antes de reaplicar los scripts SQL oficiales.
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

    # Colisión de nombre de índice canónico ocupado por una tabla ajena del mismo esquema:
    # CREATE INDEX IF NOT EXISTS no podría crearlo ni debemos eliminar índices de otras tablas.
    if gaps.get("index_name_collisions"):
        collisions_detail = ", ".join(sorted(gaps["index_name_collisions"]))
        raise RuntimeError(
            "Colisión de nombres de índice en el esquema PostgreSQL actual: "
            f"{collisions_detail}. Renombre o elimine el índice conflictivo en la tabla ajena antes de iniciar."
        )

    missing_tables = gaps.get("missing_tables", set())
    incompatible_indexes = gaps.get("incompatible_indexes", set())
    incompatible_policies = gaps.get("rls_incompatible_policies", set())

    needs_eval_migration = any(
        k in gaps
        for k in (
            "predictions_missing",
            "predictions_not_null",
            "predictions_missing_indexes",
            "training_datasets_missing",
        )
    ) or bool(incompatible_indexes & {"uq_predictions_csv_row_hash", "idx_predictions_row_hash", "idx_predictions_effective_validated_desc"})

    needs_base_schema = bool(missing_tables) or any(
        k in gaps
        for k in (
            "base_indexes_missing",
            "incompatible_indexes",
            "rls_disabled_tables",
            "rls_missing_policies",
            "rls_incompatible_policies",
        )
    )

    scripts_to_run: List[Tuple[str, str]] = []

    if missing_tables == set(REQUIRED_TABLES):
        if not schema_path.exists():
            raise FileNotFoundError(
                f"No se encontró el script de inicialización requerido '{schema_path}' "
                f"para crear las tablas faltantes: {sorted(missing_tables)}."
            )
        scripts_to_run.append((schema_path.name, schema_path.read_text(encoding="utf-8")))
    else:
        # 1. Crear primero únicamente las tablas faltantes (sin índices sobre tablas heredadas)
        if missing_tables:
            ddl_blocks = [
                _MISSING_TABLE_CREATE_DDL[t]
                for t in REQUIRED_TABLES
                if t in missing_tables
            ]
            scripts_to_run.append((f"create_missing_tables({','.join(sorted(missing_tables))})", "\n".join(ddl_blocks)))

        # 2. Eliminar índices o políticas del mismo nombre con definición incompatible antes de recrearlos
        drop_stmts: List[str] = []
        for idx_name in sorted(incompatible_indexes):
            if re.fullmatch(r"[a-z_][a-z0-9_]*", idx_name):
                drop_stmts.append(f"DROP INDEX IF EXISTS {idx_name};")
        for tbl in sorted(incompatible_policies):
            if tbl in EXPECTED_SERVICE_POLICIES:
                drop_stmts.append(f"DROP POLICY IF EXISTS {EXPECTED_SERVICE_POLICIES[tbl]} ON {tbl};")
        if drop_stmts:
            scripts_to_run.append(("drop_incompatible_objects", "\n".join(drop_stmts)))

        # 3. Aplicar migración de Evaluación Final sobre tablas existentes antes del replay de schema.sql
        if needs_eval_migration or missing_tables:
            if not migration_path.exists():
                raise FileNotFoundError(
                    f"No se encontró el script de migración requerido '{migration_path}' "
                    f"para resolver: {sorted(gaps.keys())}."
                )
            scripts_to_run.append((migration_path.name, migration_path.read_text(encoding="utf-8")))

        # 4. Aplicar schema.sql para garantizar todos los índices base y políticas RLS oficiales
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
            k in remaining_gaps
            for k in (
                "base_indexes_missing",
                "incompatible_indexes",
                "rls_disabled_tables",
                "rls_missing_policies",
                "rls_incompatible_policies",
            )
        ):
            remedy = (
                "aplique 'db/schema.sql' (y 'db/migration_evaluacion_final.sql' si ya tenía datos heredados) "
                "reemplazando cualquier índice o política incompatible con un rol que tenga permisos DDL"
            )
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

    if last_mig_err is not None:
        raise RuntimeError(
            "La transacción de verificación/migración PostgreSQL falló inesperadamente; "
            "verifique 'db/schema.sql' y 'db/migration_evaluacion_final.sql' antes de iniciar."
        ) from last_mig_err
