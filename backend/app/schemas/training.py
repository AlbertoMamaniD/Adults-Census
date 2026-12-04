from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class UploadDatasetResponse(BaseModel):
    status: str = Field(..., description="Estado de la operación", examples=["success"])
    filename: str = Field(..., description="Nombre del archivo procesado", examples=["adult_actualizado.csv"])
    dataset_id: int = Field(..., description="ID de auditoría asignado en training_datasets", examples=[1])
    total_rows: int = Field(..., description="Cantidad total de filas enviadas en el CSV", examples=[200])
    rows_ingested: int = Field(..., description="Alias retrocompatible de inserted_rows", examples=[120])
    inserted_rows: int = Field(..., description="Cantidad de filas válidas nuevas registradas en la BD", examples=[120])
    duplicate_rows: int = Field(..., description="Cantidad de filas omitidas por duplicidad contra la BD o el mismo CSV", examples=[30])
    invalid_rows: int = Field(..., description="Cantidad de filas rechazadas por errores de validación", examples=[50])
    total_db_rows: int = Field(..., description="Total acumulado de filas en la tabla predictions", examples=[5120])
    trainable_db_rows: int = Field(..., description="Total acumulado de filas con resultado REAL listas para entrenamiento", examples=[5120])
    message: str = Field(
        ...,
        description="Resumen detallado de filas enviadas, cargadas, duplicadas e inválidas",
        examples=[
            "Se enviaron 200 filas para carga: Se cargaron exitosamente 120 filas, 30 filas no fueron cargadas por duplicidad, 50 filas eran inválidas."
        ],
    )
    sample_errors: List[str] = Field(default_factory=list, description="Muestra de los primeros motivos de rechazo en filas inválidas")


class DatabaseTrainingStatsResponse(BaseModel):
    total_records: int = Field(..., description="Total de registros almacenados en la tabla predictions")
    csv_records: int = Field(..., description="Registros cargados mediante CSV (IA = NULL, REAL = poblado)")
    ai_predictions: int = Field(..., description="Predicciones generadas en vivo por la IA")
    human_validated_predictions: int = Field(..., description="Predicciones de IA validadas a mano con resultado REAL")
    pending_validation_predictions: int = Field(..., description="Predicciones de IA sin validación humana (excluidas del entrenamiento)")
    trainable_records: int = Field(..., description="Total de registros con resultado REAL usados al reentrenar (csv_records + human_validated_predictions)")
    trainable_positive: int = Field(..., description="Registros entrenables con clase REAL '>50K'")
    trainable_negative: int = Field(..., description="Registros entrenables con clase REAL '<=50K'")


class RetrainRequest(BaseModel):
    dataset_id: Optional[int] = Field(
        default=None,
        description="Parámetro opcional de auditoría. El reentrenamiento siempre usa los registros con resultado REAL en la base de datos.",
        examples=[1],
    )


class RetrainResponse(BaseModel):
    status: str = Field(..., description="Estado del pipeline", examples=["success"])
    message: str = Field(..., description="Resumen de ejecución", examples=["Pipeline CRISP-ML(Q) completado con éxito."])
    new_model_version: str = Field(..., description="Identificador de la nueva versión de artefacto generada", examples=["v20261118153000"])
    updated_metrics: Dict[str, Any] = Field(..., description="Métricas de evaluación del nuevo modelo entrenado")
    threshold: Optional[float] = Field(default=None, description="Nuevo umbral robusto calibrado")
    training_rows_used: Optional[int] = Field(default=None, description="Total de filas con resultado REAL usadas en el entrenamiento desde la BD")
    csv_rows_used: Optional[int] = Field(default=None, description="Filas provenientes de cargas CSV usadas en el entrenamiento")
    human_validated_rows_used: Optional[int] = Field(default=None, description="Predicciones validadas a mano por humanos usadas en el entrenamiento")


class RetrainStatusUpdate(BaseModel):
    stage: str = Field(..., description="Fase del pipeline (preprocessing, training, evaluating, completed, error)")
    progress: int = Field(..., ge=0, le=100, description="Porcentaje de avance (0-100)")
    message: str = Field(..., description="Detalle textual del paso actual")
    payload: Optional[Dict[str, Any]] = Field(default=None, description="Datos adicionales o métricas intermedias")
