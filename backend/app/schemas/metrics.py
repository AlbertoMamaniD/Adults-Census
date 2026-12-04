from typing import Any, Dict, Optional
from pydantic import BaseModel, Field


class ConfusionMatrix(BaseModel):
    tn: int = Field(..., description="Verdaderos Negativos (<=50K clasificados como <=50K)")
    fp: int = Field(..., description="Falsos Positivos (<=50K clasificados como >50K - Riesgo Mora Crítico)")
    fn: int = Field(..., description="Falsos Negativos (>50K clasificados como <=50K - Costo Oportunidad)")
    tp: int = Field(..., description="Verdaderos Positivos (>50K clasificados como >50K - Clientes Solventes)")


class MetricsDetails(BaseModel):
    mcc: float = Field(..., description="Matthews Correlation Coefficient (Métrica Principal >= 0.55)")
    precision: float = Field(..., description="Precisión en clase positiva (>= 0.75)")
    recall: float = Field(..., description="Sensibilidad / Recall en clase positiva (>= 0.60)")
    roc_auc: float = Field(..., description="Área bajo la curva ROC (>= 0.90)")
    accuracy: float = Field(..., description="Exactitud global")
    f1: Optional[float] = Field(default=None, description="F1-Score armónico")
    confusion_matrix: ConfusionMatrix = Field(..., description="Matriz de confusión detallada")
    expected_cost: Optional[float] = Field(default=None, description="Costo asimétrico esperado (3*FP + 1*FN)")
    training_rows_used: Optional[int] = Field(default=None, description="Total de registros con resultado REAL usados en el entrenamiento")
    csv_rows_used: Optional[int] = Field(default=None, description="Filas provenientes de carga CSV usadas en entrenamiento")
    human_validated_rows_used: Optional[int] = Field(default=None, description="Predicciones validadas a mano usadas en entrenamiento")
    used_fallback_threshold: Optional[bool] = Field(default=None, description="Indica si se aplicó umbral de respaldo de costo mínimo por lote pequeño")
    meets_pr_targets: Optional[bool] = Field(default=None, description="Indica si el modelo cumple simultáneamente Precisión >= 75% y Recall >= 60%")


class ModelMetricsResponse(BaseModel):
    model_version: str = Field(..., description="Versión inmutable del modelo activo")
    model_name: str = Field(..., description="Nombre del algoritmo clasificador")
    trained_at: str = Field(..., description="Fecha y hora de entrenamiento (ISO 8601 UTC)")
    threshold: float = Field(..., description="Umbral de decisión calibrado")
    metrics: MetricsDetails = Field(..., description="Métricas de desempeño validadas")
    parameters: Optional[Dict[str, Any]] = Field(default_factory=dict, description="Hiperparámetros relevantes")


class ModelVersionItem(BaseModel):
    id: int = Field(..., description="ID secuencial en la tabla model_runs")
    model_version: str = Field(..., description="Identificador único de la versión del modelo")
    model_name: str = Field(..., description="Nombre del clasificador")
    trained_at: str = Field(..., description="Fecha y hora de entrenamiento (ISO 8601 UTC)")
    threshold: float = Field(..., description="Umbral de decisión calibrado")
    is_active: bool = Field(..., description="Indica si está marcado como activo en base de datos")
    is_serving: bool = Field(..., description="Indica si es exactamente el modelo sirviendo inferencias en memoria")
    can_activate: bool = Field(..., description="Indica si sus artefactos (.joblib y .json) existen en disco para activación inmediata")
    metrics: MetricsDetails = Field(..., description="Métricas de evaluación de esta versión")


class ActivateModelResponse(BaseModel):
    status: str = Field(..., description="Estado de la operación", examples=["success"])
    message: str = Field(..., description="Mensaje de confirmación del cambio de versión")
    previous_model_version: str = Field(..., description="Versión que estaba sirviendo anteriormente")
    active_model_version: str = Field(..., description="Nueva versión activa en producción")
    threshold: float = Field(..., description="Umbral de decisión del modelo recién activado")
    metrics: MetricsDetails = Field(..., description="Métricas actualizadas del modelo recién activado")
