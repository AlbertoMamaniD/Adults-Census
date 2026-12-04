from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator


class PredictionHistoryItem(BaseModel):
    id: int = Field(..., description="ID único del registro en base de datos")
    created_at: datetime = Field(..., description="Marca temporal del registro (UTC)")
    model_version: Optional[str] = Field(default=None, description="Versión del modelo empleada (NULL si vino por carga CSV)")
    input_data: Dict[str, Any] = Field(..., description="Datos demográficos y socioeconómicos del cliente")
    predicted_class: Optional[str] = Field(default=None, description="Resultado generado por la IA ('>50K' o '<=50K'). NULL en cargas CSV")
    actual_class: Optional[str] = Field(default=None, description="Resultado REAL ('>50K' o '<=50K') cargado desde CSV o validado a mano por un humano")
    actual_income_usd: Optional[float] = Field(default=None, description="Ingreso anual real exacto en USD ingresado por el encargado (opcional)")
    probability: Optional[float] = Field(default=None, description="Probabilidad estimada de pertenencia a clase positiva (NULL en cargas CSV)")
    latency_ms: Optional[float] = Field(default=None, description="Latencia de procesamiento en milisegundos (NULL en cargas CSV)")
    source: str = Field(default="prediction", description="Origen del registro: 'prediction' o 'csv_upload'")

    class Config:
        from_attributes = True


class ActualClassUpdateRequest(BaseModel):
    actual_class: Optional[Literal[">50K", "<=50K"]] = Field(
        default=None,
        description="Clase REAL confirmada por un humano ('>50K' o '<=50K'). Si se envía 'actual_income_usd', se calcula automáticamente.",
        examples=[">50K"],
    )
    actual_income_usd: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100_000_000.0,
        description="Ingreso anual real en dólares USD (ej. 65000 -> '>50K', 32000 -> '<=50K').",
        examples=[65000.0],
    )

    @model_validator(mode="after")
    def resolve_actual_class(self):
        if self.actual_income_usd is not None:
            derived = ">50K" if self.actual_income_usd > 50000.0 else "<=50K"
            self.actual_class = derived
        elif self.actual_class is None:
            raise ValueError("Debe proporcionar 'actual_income_usd' (monto real en USD) o 'actual_class' ('>50K' / '<=50K').")
        return self


class HistoryResponse(BaseModel):
    total: int = Field(..., description="Cantidad total de registros")
    limit: int = Field(..., description="Límite por página")
    offset: int = Field(..., description="Desplazamiento aplicado")
    items: List[PredictionHistoryItem] = Field(..., description="Lista de registros históricos")
