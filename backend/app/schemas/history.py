from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class PredictionHistoryItem(BaseModel):
    id: int = Field(..., description="ID único del registro en base de datos")
    created_at: datetime = Field(..., description="Marca temporal del registro (UTC)")
    model_version: Optional[str] = Field(default=None, description="Versión del modelo empleada (NULL si vino por carga CSV)")
    input_data: Dict[str, Any] = Field(..., description="Datos demográficos y socioeconómicos del cliente")
    predicted_class: Optional[str] = Field(default=None, description="Resultado generado por la IA ('>50K' o '<=50K'). NULL en cargas CSV")
    actual_class: Optional[str] = Field(default=None, description="Resultado REAL ('>50K' o '<=50K') cargado desde CSV o validado a mano por un humano")
    probability: Optional[float] = Field(default=None, description="Probabilidad estimada de pertenencia a clase positiva (NULL en cargas CSV)")
    latency_ms: Optional[float] = Field(default=None, description="Latencia de procesamiento en milisegundos (NULL en cargas CSV)")
    source: str = Field(default="prediction", description="Origen del registro: 'prediction' o 'csv_upload'")

    class Config:
        from_attributes = True


class ActualClassUpdateRequest(BaseModel):
    actual_class: Literal[">50K", "<=50K"] = Field(
        ...,
        description="Resultado REAL confirmado por un humano ('>50K' o '<=50K') para habilitar este registro en futuros reentrenamientos.",
        examples=[">50K"],
    )


class HistoryResponse(BaseModel):
    total: int = Field(..., description="Cantidad total de registros")
    limit: int = Field(..., description="Límite por página")
    offset: int = Field(..., description="Desplazamiento aplicado")
    items: List[PredictionHistoryItem] = Field(..., description="Lista de registros históricos")
