-- =============================================================================
-- Migración Idempotente: Evaluación Final (BD Unificada sin Archivos CSV)
-- Aplica los cambios sobre una instancia existente de Supabase PostgreSQL
-- sin perder los datos históricos existentes.
-- =============================================================================

-- 1. Asegurar existencia de las columnas de inferencia IA (esquemas heredados parciales) y hacerlas nullables
ALTER TABLE predictions
    ADD COLUMN IF NOT EXISTS model_version VARCHAR(40) NULL,
    ADD COLUMN IF NOT EXISTS predicted_class VARCHAR(10) NULL,
    ADD COLUMN IF NOT EXISTS probability DOUBLE PRECISION NULL,
    ADD COLUMN IF NOT EXISTS latency_ms DOUBLE PRECISION NULL;

ALTER TABLE predictions ALTER COLUMN model_version DROP NOT NULL;
ALTER TABLE predictions ALTER COLUMN predicted_class DROP NOT NULL;
ALTER TABLE predictions ALTER COLUMN probability DROP NOT NULL;
ALTER TABLE predictions ALTER COLUMN latency_ms DROP NOT NULL;

-- 2. Agregar columnas de Resultado REAL, Ingreso Real en USD, Fecha de Validación, Origen y Hash de Deduplicación
ALTER TABLE predictions
    ADD COLUMN IF NOT EXISTS actual_class VARCHAR(10) NULL,
    ADD COLUMN IF NOT EXISTS actual_income_usd DOUBLE PRECISION NULL,
    ADD COLUMN IF NOT EXISTS validated_at TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS source VARCHAR(20) NOT NULL DEFAULT 'prediction',
    ADD COLUMN IF NOT EXISTS row_hash VARCHAR(64) NULL;

-- Backfill de validated_at para registros validados previamente
UPDATE predictions
SET validated_at = created_at
WHERE actual_class IS NOT NULL AND validated_at IS NULL;

-- 3. Constraints de validación en predictions (idempotentes, acotados a la tabla del esquema activo)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'predictions'::regclass AND conname = 'chk_predictions_actual_class') THEN
        ALTER TABLE predictions
            ADD CONSTRAINT chk_predictions_actual_class
            CHECK (actual_class IS NULL OR actual_class IN ('>50K', '<=50K'));
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'predictions'::regclass AND conname = 'chk_predictions_actual_income_usd') THEN
        ALTER TABLE predictions
            ADD CONSTRAINT chk_predictions_actual_income_usd
            CHECK (actual_income_usd IS NULL OR actual_income_usd >= 0.0);
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'predictions'::regclass AND conname = 'chk_predictions_source') THEN
        ALTER TABLE predictions
            ADD CONSTRAINT chk_predictions_source
            CHECK (source IN ('prediction', 'csv_upload'));
    END IF;
END $$;

-- 4. Índices de alto rendimiento en predictions (reemplazar índice previo por índice de expresión exacto)
CREATE INDEX IF NOT EXISTS idx_predictions_source ON predictions (source);
CREATE INDEX IF NOT EXISTS idx_predictions_actual_class_not_null ON predictions (id) WHERE actual_class IS NOT NULL;
DROP INDEX IF EXISTS idx_predictions_validated_at_desc;
CREATE INDEX IF NOT EXISTS idx_predictions_effective_validated_desc
    ON predictions (COALESCE(validated_at, created_at) DESC, id DESC)
    WHERE actual_class IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_predictions_row_hash ON predictions (row_hash) WHERE row_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_predictions_csv_row_hash ON predictions (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL;

-- 5. Actualizar training_datasets para almacenar reporte fila por fila y permitir row_count = 0
ALTER TABLE training_datasets
    ADD COLUMN IF NOT EXISTS total_rows INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS inserted_rows INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS duplicate_rows INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS invalid_rows INTEGER NOT NULL DEFAULT 0;

DO $$
DECLARE
    cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'training_datasets'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%row_count > 0%'
    LOOP
        EXECUTE format('ALTER TABLE training_datasets DROP CONSTRAINT %I', cname);
    END LOOP;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'training_datasets'::regclass AND conname = 'chk_training_datasets_row_count_nonneg') THEN
        ALTER TABLE training_datasets
            ADD CONSTRAINT chk_training_datasets_row_count_nonneg
            CHECK (row_count >= 0);
    END IF;
END $$;
