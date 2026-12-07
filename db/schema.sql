-- =============================================================================
-- Script DDL Profesional: Base de Datos para Servicio de IA y CRISP-ML(Q)
-- Gestor: PostgreSQL 15+ / Supabase
-- Autor: Alberto Esteban Mamani Donaire
-- Descripción:
--   Implementa el almacenamiento relacional y semiestructurado para:
--   1. Versionado, parámetros y métricas de modelos de IA (model_runs).
--   2. Registro unificado de inferencias, cargas CSV y validación humana (predictions).
--      - predicted_class: Resultado generado por la IA (NULL si vino por carga CSV).
--      - actual_class: Resultado REAL (del CSV o ingresado a mano por un humano).
--      - Reentrenamiento usa EXCLUSIVAMENTE filas con actual_class IS NOT NULL.
--   3. Trazabilidad y reporte de cargas CSV fila por fila (training_datasets).
-- =============================================================================

-- Extensiones recomendadas en PostgreSQL
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- =============================================================================
-- 1. TABLA: model_runs (Ciclos de vida y métricas del modelo de IA)
-- =============================================================================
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

COMMENT ON TABLE model_runs IS 'Almacena versiones, hiperparámetros y métricas de calidad de cada modelo entrenado según CRISP-ML(Q).';
COMMENT ON COLUMN model_runs.model_version IS 'Identificador semántico o timestamp único de la versión del modelo (ej. v20261117002816).';
COMMENT ON COLUMN model_runs.threshold IS 'Umbral de decisión óptimo calibrado en el conjunto de validación para minimizar la función de costo 3:1.';
COMMENT ON COLUMN model_runs.metrics IS 'Objeto JSONB con métricas de evaluación: MCC, ROC-AUC, Precision, Recall, F1 y Matriz de Confusión.';
COMMENT ON COLUMN model_runs.parameters IS 'Objeto JSONB con los hiperparámetros óptimos seleccionados durante el modelado.';
COMMENT ON COLUMN model_runs.is_active IS 'Flag booleano que indica cuál es el modelo desplegado actualmente en producción.';

-- Restricción de unicidad: Garantizar que únicamente un solo modelo pueda estar activo simultáneamente
CREATE UNIQUE INDEX IF NOT EXISTS uq_model_runs_single_active ON model_runs (is_active) WHERE is_active = TRUE;

-- =============================================================================
-- 2. TABLA: predictions (Inferencias de IA, cargas CSV y validación humana)
-- =============================================================================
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

COMMENT ON TABLE predictions IS 'Tabla central de registros: almacena tanto inferencias de IA como filas cargadas desde CSV y validaciones humanas (ground truth).';
COMMENT ON COLUMN predictions.input_data IS 'Payload JSONB completo con las 12 características demográficas y laborales normalizadas.';
COMMENT ON COLUMN predictions.predicted_class IS 'Resultado generado por la IA (>50K o <=50K). NULL para filas ingresadas mediante carga CSV.';
COMMENT ON COLUMN predictions.actual_class IS 'Resultado REAL (>50K o <=50K) ingresado por el usuario o cargado desde CSV. Única fuente válida para reentrenamiento.';
COMMENT ON COLUMN predictions.probability IS 'Probabilidad calculada por el modelo para la clase positiva (>50K). NULL para cargas CSV.';
COMMENT ON COLUMN predictions.latency_ms IS 'Tiempo de ejecución de la inferencia en milisegundos. NULL para cargas CSV.';
COMMENT ON COLUMN predictions.source IS 'Origen del registro: prediction (inferencia en vivo) o csv_upload (ingesta masiva desde IU).';
COMMENT ON COLUMN predictions.row_hash IS 'Hash SHA-256 canónico de las 12 características + actual_class para detección rápida de duplicados.';

-- =============================================================================
-- 3. TABLA: training_datasets (Auditoría de cargas CSV hacia la BD)
-- =============================================================================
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

COMMENT ON TABLE training_datasets IS 'Registro y trazabilidad de cada lote CSV validado fila por fila e ingerido en la tabla predictions.';

-- =============================================================================
-- 4. ÍNDICES DE ALTO RENDIMIENTO
-- =============================================================================
-- Optimización de consultas cronológicas para el endpoint GET /history
CREATE INDEX IF NOT EXISTS idx_predictions_created_at_desc ON predictions (created_at DESC);

-- Optimización de filtrado por versión de modelo
CREATE INDEX IF NOT EXISTS idx_predictions_model_version ON predictions (model_version);

-- Optimización de filtrado por origen (prediction vs csv_upload)
CREATE INDEX IF NOT EXISTS idx_predictions_source ON predictions (source);

-- Optimización de búsqueda y ordenamiento por fecha efectiva de validación (ventana acotada sin sort)
CREATE INDEX IF NOT EXISTS idx_predictions_actual_class_not_null ON predictions (id) WHERE actual_class IS NOT NULL;
DROP INDEX IF EXISTS idx_predictions_validated_at_desc;
CREATE INDEX IF NOT EXISTS idx_predictions_effective_validated_desc
    ON predictions (COALESCE(validated_at, created_at) DESC, id DESC)
    WHERE actual_class IS NOT NULL;

-- Optimización de deduplicación por hash SHA-256
CREATE INDEX IF NOT EXISTS idx_predictions_row_hash ON predictions (row_hash) WHERE row_hash IS NOT NULL;

-- Unicidad estricta para evitar cargas CSV concurrentes duplicadas
CREATE UNIQUE INDEX IF NOT EXISTS uq_predictions_csv_row_hash ON predictions (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL;

-- Índice GIN para búsquedas y consultas complejas dentro del JSONB de entrada
CREATE INDEX IF NOT EXISTS idx_predictions_input_data_gin ON predictions USING GIN (input_data);

-- Optimización para obtener el modelo activo en O(1)
CREATE INDEX IF NOT EXISTS idx_model_runs_is_active ON model_runs (is_active) WHERE is_active = TRUE;

-- =============================================================================
-- 5. SEGURIDAD Y POLÍTICAS (Supabase Row Level Security)
-- =============================================================================
ALTER TABLE IF EXISTS model_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS predictions ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS training_datasets ENABLE ROW LEVEL SECURITY;

-- Políticas permisivas por defecto para el backend de servicio (acotadas al esquema activo)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies WHERE schemaname = current_schema() AND tablename = 'model_runs' AND policyname = 'service_access_model_runs'
    ) THEN
        CREATE POLICY service_access_model_runs ON model_runs FOR ALL USING (true) WITH CHECK (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies WHERE schemaname = current_schema() AND tablename = 'predictions' AND policyname = 'service_access_predictions'
    ) THEN
        CREATE POLICY service_access_predictions ON predictions FOR ALL USING (true) WITH CHECK (true);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_policies WHERE schemaname = current_schema() AND tablename = 'training_datasets' AND policyname = 'service_access_training_datasets'
    ) THEN
        CREATE POLICY service_access_training_datasets ON training_datasets FOR ALL USING (true) WITH CHECK (true);
    END IF;
END $$;
