import logging
from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger("sqlite_migrations")


def upgrade_sqlite_schema(engine: Engine) -> None:
    """
    Migración idempotente para bases de datos SQLite locales creadas con el esquema anterior.
    Preserva todos los registros existentes y actualiza:
      - `predictions`: hace nullables model_version, predicted_class, probability y latency_ms,
        agrega actual_class, actual_income_usd, source y row_hash, y crea los índices parciales.
      - `training_datasets`: agrega total_rows, inserted_rows, duplicate_rows e invalid_rows,
        y reemplaza cualquier CHECK antiguo `row_count > 0` por `row_count >= 0`.
    """
    if engine.dialect.name != "sqlite":
        return

    with engine.begin() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            ).fetchall()
        }

        # 1. Migración de tabla `predictions`
        if "predictions" in tables:
            cols_info = conn.execute(text("PRAGMA table_info(predictions)")).fetchall()
            # (cid, name, type, notnull, dflt_value, pk)
            col_map = {row[1]: {"notnull": row[3]} for row in cols_info}

            required_new_cols = {"actual_class", "actual_income_usd", "validated_at", "source", "row_hash"}
            nullable_ai_cols = {"model_version", "predicted_class", "probability", "latency_ms"}

            missing_cols = required_new_cols - set(col_map.keys())
            strict_ai_cols = {
                c for c in nullable_ai_cols if c in col_map and col_map[c]["notnull"] == 1
            }

            if missing_cols or strict_ai_cols:
                logger.info(
                    f"Actualizando tabla SQLite 'predictions' (faltantes={sorted(missing_cols)}, "
                    f"not-null heredados={sorted(strict_ai_cols)})..."
                )
                conn.execute(text("PRAGMA foreign_keys = OFF"))
                try:
                    conn.execute(text("DROP TABLE IF EXISTS predictions__migrated"))
                    conn.execute(
                        text(
                            """
                            CREATE TABLE predictions__migrated (
                                id INTEGER PRIMARY KEY,
                                created_at DATETIME NOT NULL,
                                model_version VARCHAR(40) NULL REFERENCES model_runs(model_version) ON DELETE RESTRICT ON UPDATE CASCADE,
                                input_data JSON NOT NULL,
                                predicted_class VARCHAR(10) NULL,
                                actual_class VARCHAR(10) NULL,
                                actual_income_usd FLOAT NULL,
                                validated_at DATETIME NULL,
                                probability FLOAT NULL,
                                latency_ms FLOAT NULL,
                                source VARCHAR(20) NOT NULL DEFAULT 'prediction',
                                row_hash VARCHAR(64) NULL
                            )
                            """
                        )
                    )

                    actual_class_expr = "actual_class" if "actual_class" in col_map else "NULL"
                    actual_usd_expr = "actual_income_usd" if "actual_income_usd" in col_map else "NULL"
                    if "validated_at" in col_map and "actual_class" in col_map:
                        validated_at_expr = "COALESCE(validated_at, CASE WHEN actual_class IS NOT NULL THEN created_at ELSE NULL END)"
                    elif "validated_at" in col_map:
                        validated_at_expr = "validated_at"
                    elif "actual_class" in col_map:
                        validated_at_expr = "CASE WHEN actual_class IS NOT NULL THEN created_at ELSE NULL END"
                    else:
                        validated_at_expr = "NULL"
                    source_expr = "COALESCE(source, 'prediction')" if "source" in col_map else "'prediction'"
                    row_hash_expr = "row_hash" if "row_hash" in col_map else "NULL"

                    conn.execute(
                        text(
                            f"""
                            INSERT INTO predictions__migrated (
                                id, created_at, model_version, input_data,
                                predicted_class, actual_class, actual_income_usd, validated_at,
                                probability, latency_ms, source, row_hash
                            )
                            SELECT
                                id, created_at, model_version, input_data,
                                predicted_class, {actual_class_expr}, {actual_usd_expr}, {validated_at_expr},
                                probability, latency_ms, {source_expr}, {row_hash_expr}
                            FROM predictions
                            """
                        )
                    )
                    conn.execute(text("DROP TABLE predictions"))
                    conn.execute(text("ALTER TABLE predictions__migrated RENAME TO predictions"))
                finally:
                    conn.execute(text("PRAGMA foreign_keys = ON"))

            # Backfill idempotente de validated_at para registros validados existentes
            conn.execute(
                text(
                    "UPDATE predictions SET validated_at = created_at "
                    "WHERE actual_class IS NOT NULL AND validated_at IS NULL"
                )
            )

            # Asegurar índices idempotentes en predictions
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_predictions_created_at ON predictions (created_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_predictions_model_version ON predictions (model_version)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_predictions_source ON predictions (source)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_predictions_row_hash ON predictions (row_hash)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_predictions_validated_at ON predictions (validated_at)"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_predictions_actual_class_not_null "
                    "ON predictions (id) WHERE actual_class IS NOT NULL"
                )
            )
            conn.execute(text("DROP INDEX IF EXISTS idx_predictions_validated_at_desc"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_predictions_effective_validated_desc "
                    "ON predictions (COALESCE(validated_at, created_at) DESC, id DESC) "
                    "WHERE actual_class IS NOT NULL"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_predictions_csv_row_hash "
                    "ON predictions (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL"
                )
            )

        # 2. Migración de tabla `training_datasets`
        if "training_datasets" in tables:
            td_cols = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(training_datasets)")).fetchall()
            }
            td_ddl_row = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'training_datasets'")
            ).fetchone()
            td_ddl = (td_ddl_row[0] if td_ddl_row and td_ddl_row[0] else "").lower()

            needs_td_rebuild = "row_count > 0" in td_ddl
            if needs_td_rebuild:
                logger.info("Reconstruyendo tabla SQLite 'training_datasets' para permitir row_count >= 0...")
                conn.execute(text("DROP TABLE IF EXISTS training_datasets__migrated"))
                conn.execute(
                    text(
                        """
                        CREATE TABLE training_datasets__migrated (
                            id INTEGER PRIMARY KEY,
                            filename VARCHAR(255) NOT NULL,
                            uploaded_at DATETIME NOT NULL,
                            row_count INTEGER NOT NULL DEFAULT 0,
                            total_rows INTEGER NOT NULL DEFAULT 0,
                            inserted_rows INTEGER NOT NULL DEFAULT 0,
                            duplicate_rows INTEGER NOT NULL DEFAULT 0,
                            invalid_rows INTEGER NOT NULL DEFAULT 0,
                            file_size_bytes BIGINT NULL,
                            status VARCHAR(50) NOT NULL DEFAULT 'processed',
                            notes TEXT NULL
                        )
                        """
                    )
                )
                tot_expr = "total_rows" if "total_rows" in td_cols else "row_count"
                ins_expr = "inserted_rows" if "inserted_rows" in td_cols else "row_count"
                dup_expr = "duplicate_rows" if "duplicate_rows" in td_cols else "0"
                inv_expr = "invalid_rows" if "invalid_rows" in td_cols else "0"
                conn.execute(
                    text(
                        f"""
                        INSERT INTO training_datasets__migrated (
                            id, filename, uploaded_at, row_count,
                            total_rows, inserted_rows, duplicate_rows, invalid_rows,
                            file_size_bytes, status, notes
                        )
                        SELECT
                            id, filename, uploaded_at, row_count,
                            {tot_expr}, {ins_expr}, {dup_expr}, {inv_expr},
                            file_size_bytes, status, notes
                        FROM training_datasets
                        """
                    )
                )
                conn.execute(text("DROP TABLE training_datasets"))
                conn.execute(text("ALTER TABLE training_datasets__migrated RENAME TO training_datasets"))
            else:
                for col_name in ("total_rows", "inserted_rows", "duplicate_rows", "invalid_rows"):
                    if col_name not in td_cols:
                        conn.execute(
                            text(f"ALTER TABLE training_datasets ADD COLUMN {col_name} INTEGER NOT NULL DEFAULT 0")
                        )
