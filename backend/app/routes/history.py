import contextlib
from datetime import datetime, timezone
import logging
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.config import settings
from app.database.connection import get_db
from app.database.models import Prediction
from app.schemas.history import ActualClassUpdateRequest, PredictionHistoryItem
from app.services.auth_service import get_current_user
from app.services.dataset_ingestion_service import (
    MAX_TOTAL_VALIDATED_ROWS,
    compute_record_hash,
    cross_process_validated_write_lock,
)

router = APIRouter(prefix="", tags=["Historial de Predicciones"])
logger = logging.getLogger("history_routes")


@router.get(
    "/history",
    response_model=List[PredictionHistoryItem],
    status_code=status.HTTP_200_OK,
    summary="Consultar historial de predicciones y cargas en BD (Autenticado)",
    description=(
        "### Auditoría Transaccional y Validación Humana (IA vs REAL)\n\n"
        "Recupera los registros de la tabla `predictions` en orden cronológico descendente, mostrando las "
        "dos columnas de resultado (`predicted_class` generado por IA y `actual_class` real confirmado por humano o CSV).\n\n"
        "**Filtros opcionales:**\n"
        "- `source`: `all`, `prediction` (solo inferencias IA), `csv_upload` (solo registros cargados vía CSV).\n"
        "- `validation_status`: `all`, `validated` (`actual_class IS NOT NULL`), `pending` (`actual_class IS NULL`)."
    ),
    responses={
        200: {"description": "Lista de registros históricos recuperados exitosamente."},
        401: {"description": "No autorizado. Token Bearer ausente o inválido."},
        422: {"description": "Parámetros de consulta fuera del rango permitido."},
    },
)
def get_prediction_history(
    limit: int = Query(50, ge=1, le=200, description="Cantidad máxima de registros a recuperar (1-200)"),
    offset: int = Query(0, ge=0, description="Desplazamiento inicial para paginación"),
    source: Optional[Literal["all", "prediction", "csv_upload"]] = Query(
        default="all",
        description="Filtrar por origen del registro ('all', 'prediction', 'csv_upload')",
    ),
    validation_status: Optional[Literal["all", "validated", "pending"]] = Query(
        default="all",
        description="Filtrar por estado de validación humana ('all', 'validated', 'pending')",
    ),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    query = db.query(Prediction)

    if source and source != "all":
        query = query.filter(Prediction.source == source)

    if validation_status == "validated":
        query = query.filter(Prediction.actual_class.isnot(None))
    elif validation_status == "pending":
        query = query.filter(Prediction.actual_class.is_(None))

    records = (
        query.order_by(Prediction.created_at.desc(), Prediction.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return records


@router.patch(
    "/history/{prediction_id}/actual",
    response_model=PredictionHistoryItem,
    status_code=status.HTTP_200_OK,
    summary="Registrar resultado REAL validado manualmente por un humano (Autenticado)",
    description=(
        "Asigna o corrige la columna `actual_class` ('>50K' o '<=50K') de una predicción registrada en la BD. "
        "Una vez validado por un humano, este registro se incluye automáticamente en los futuros reentrenamientos "
        "desde la base de datos y se recalcula su `row_hash` para evitar duplicados en cargas CSV posteriores."
    ),
    responses={
        200: {"description": "Resultado real actualizado y habilitado para reentrenamiento."},
        401: {"description": "No autorizado. Token Bearer ausente o inválido."},
        404: {"description": "Registro de predicción no encontrado."},
    },
)
def update_prediction_actual_class(
    prediction_id: int,
    payload: ActualClassUpdateRequest,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    # Qodo PR #7 Findings #2 y #3: Serializar la validación humana con la ingesta CSV
    # a nivel de base de datos / entre procesos para garantizar cuota global y evitar
    # carreras de deduplicación cruzada (source='prediction' vs source='csv_upload').
    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    lock_cm = (
        contextlib.nullcontext()
        if dialect_name == "postgresql"
        else cross_process_validated_write_lock(settings.ARTIFACTS_DIR)
    )

    with lock_cm:
        if dialect_name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(742199)"))

        record = db.query(Prediction).filter(Prediction.id == prediction_id).first()
        if not record:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Registro de predicción con ID {prediction_id} no encontrado.",
            )

        # Verificar cuota global cuando una predicción sin validar pasa a ser entrenable por primera vez
        if record.actual_class is None:
            current_trainable = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()
            if current_trainable >= MAX_TOTAL_VALIDATED_ROWS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Se alcanzó la cuota global máxima de {MAX_TOTAL_VALIDATED_ROWS:,} registros validados en BD. "
                        "No se pueden habilitar nuevas validaciones hasta liberar cuota."
                    ),
                )

        record.actual_class = payload.actual_class
        record.actual_income_usd = round(float(payload.actual_income_usd), 2) if payload.actual_income_usd is not None else None
        record.validated_at = datetime.now(timezone.utc)

        # Qodo PR #7 Finding #7: Nunca preservar un hash antiguo tras cambiar actual_class si falla el recálculo
        if isinstance(record.input_data, dict):
            try:
                record.row_hash = compute_record_hash(record.input_data, payload.actual_class)
            except Exception:
                logger.exception(
                    "Error recalculando row_hash para predicción ID %s tras actualizar actual_class; se limpia el hash previo.",
                    prediction_id,
                )
                record.row_hash = None
        else:
            record.row_hash = None

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ya existe un registro idéntico con ese mismo resultado REAL en la base de datos.",
            )
        db.refresh(record)
        return record
