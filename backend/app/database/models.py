from datetime import datetime, timezone
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import JSON
from app.database.connection import Base, engine

# Usar JSONB si el motor es PostgreSQL, sino JSON generico
JsonType = JSONB if engine.dialect.name == "postgresql" else JSON


class ModelRun(Base):
    __tablename__ = "model_runs"

    id = Column(Integer, primary_key=True, index=True)
    model_version = Column(String(40), unique=True, nullable=False, index=True)
    model_name = Column(String(100), nullable=False)
    trained_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    threshold = Column(Float, nullable=False)
    metrics = Column(JsonType, nullable=False)
    parameters = Column(JsonType, nullable=False, default=dict)
    is_active = Column(Boolean, default=False, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index(
            "uq_model_runs_single_active",
            "is_active",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
    )


class Prediction(Base):
    __tablename__ = "predictions"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False, index=True)
    model_version = Column(
        String(40),
        ForeignKey("model_runs.model_version", onupdate="CASCADE", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    input_data = Column(JsonType, nullable=False)
    # Resultado generado por la IA (NULL cuando el registro ingresa por carga CSV)
    predicted_class = Column(String(10), nullable=True)
    # Resultado REAL (ingresado desde CSV o validado manualmente por humano). Unica fuente para reentrenar.
    actual_class = Column(String(10), nullable=True)
    # Monto real anual en USD ingresado opcionalmente por el encargado (si >50000 => '>50K', sino '<=50K')
    actual_income_usd = Column(Float, nullable=True)
    # Marca temporal de cuando se confirmó el resultado REAL (validación humana o carga CSV)
    validated_at = Column(DateTime(timezone=True), nullable=True, index=True)
    probability = Column(Float, nullable=True)
    latency_ms = Column(Float, nullable=True)
    # Origen del registro: 'prediction' (inferencia IA) o 'csv_upload' (carga masiva desde IU)
    source = Column(String(20), nullable=False, default="prediction", index=True)
    # Hash SHA-256 canonico de las 12 features normalizadas + actual_class para deduplicacion O(1)
    row_hash = Column(String(64), nullable=True, index=True)

    __table_args__ = (
        Index(
            "uq_predictions_csv_row_hash",
            "row_hash",
            unique=True,
            postgresql_where=text("source = 'csv_upload' AND row_hash IS NOT NULL"),
            sqlite_where=text("source = 'csv_upload' AND row_hash IS NOT NULL"),
        ),
        Index(
            "idx_predictions_actual_class_not_null",
            "id",
            postgresql_where=text("actual_class IS NOT NULL"),
            sqlite_where=text("actual_class IS NOT NULL"),
        ),
        Index(
            "idx_predictions_effective_validated_desc",
            func.coalesce(validated_at, created_at).desc(),
            id.desc(),
            postgresql_where=text("actual_class IS NOT NULL"),
            sqlite_where=text("actual_class IS NOT NULL"),
        ),
    )


class TrainingDataset(Base):
    __tablename__ = "training_datasets"

    id = Column(Integer, primary_key=True, index=True)
    filename = Column(String(255), nullable=False)
    uploaded_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    row_count = Column(Integer, nullable=False, default=0)
    total_rows = Column(Integer, nullable=False, default=0)
    inserted_rows = Column(Integer, nullable=False, default=0)
    duplicate_rows = Column(Integer, nullable=False, default=0)
    invalid_rows = Column(Integer, nullable=False, default=0)
    file_size_bytes = Column(BigInteger, nullable=True)
    status = Column(String(50), default="processed", nullable=False)
    notes = Column(Text, nullable=True)
