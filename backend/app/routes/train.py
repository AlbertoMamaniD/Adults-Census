import asyncio
import logging
import os
from pathlib import Path
import time
from typing import Any, Optional, Tuple, Union

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import case, func, text
from sqlalchemy.orm import Session

from app.config import settings
import app.database.connection as db_connection
from app.database.connection import SessionLocal, get_db
from app.database.models import Prediction
from app.schemas.training import (
    DatabaseTrainingStatsResponse,
    RetrainRequest,
    RetrainResponse,
    UploadDatasetResponse,
)
from app.services.auth_service import get_current_user
from app.services.dataset_ingestion_service import (
    MAX_FILENAME_LENGTH,
    ingest_csv_bytes_to_db,
)
from app.services.ml_service import ml_service
from app.services.retrain_service import emit_progress, run_retrain_pipeline

router = APIRouter(prefix="", tags=["Entrenamiento y MLOps"])
logger = logging.getLogger("train_routes")

# Bloqueos concurrentes en proceso (ruta rápida) + bloqueos entre workers (Qodo PR #7 Finding #6)
_is_retraining_lock = asyncio.Lock()
_is_uploading_lock = asyncio.Lock()

PG_RETRAIN_LOCK_KEY = 742200
PG_UPLOAD_LOCK_KEY = 742201

MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB límite
CHUNK_SIZE_BYTES = 1024 * 1024          # 1 MB por chunk de lectura


def _acquire_cross_process_lock(lock_name: str, pg_key: int, blocking: bool = False) -> Optional[Tuple[str, Any]]:
    """
    Adquiere un bloqueo entre procesos/workers (Qodo PR #7 Finding #6):
      - En PostgreSQL utiliza advisory lock a nivel de sesión (`pg_try_advisory_lock` / `pg_advisory_lock`).
      - En SQLite/local utiliza bloqueo de archivo OS (`msvcrt.LK_NBLCK`/`LK_LOCK` o `fcntl.LOCK_NB`/`LOCK_EX`).
    Retorna un handle liberado por `_release_cross_process_lock` o `None` si no pudo adquirirse sin bloquear.
    """
    if db_connection.engine.dialect.name == "postgresql":
        # AUTOCOMMIT evita mantener sesiones 'idle in transaction' durante cargas o reentrenamientos largos
        conn = db_connection.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            if blocking:
                conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": pg_key})
                return ("pg", (conn, pg_key))
            acquired = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": pg_key}).scalar())
            if acquired:
                return ("pg", (conn, pg_key))
            conn.close()
            return None
        except Exception:
            conn.close()
            raise

    lock_path = settings.ARTIFACTS_DIR / f".{lock_name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking:
                        f.close()
                        return None
                    time.sleep(0.05)
        else:
            import fcntl
            mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), mode)
        return ("file", f)
    except OSError:
        f.close()
        return None


def _release_cross_process_lock(handle: Optional[Tuple[str, Any]]) -> None:
    if not handle:
        return
    kind, resource = handle
    if kind == "pg":
        conn, pg_key = resource
        try:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": pg_key})
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
    elif kind == "file":
        f = resource
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            try:
                f.close()
            except Exception:
                pass


def _is_cross_process_lock_held(lock_name: str, pg_key: int) -> bool:
    """Comprueba sin bloquear si otro worker mantiene activo el bloqueo indicado."""
    probe = _acquire_cross_process_lock(lock_name, pg_key, blocking=False)
    if probe is None:
        return True
    _release_cross_process_lock(probe)
    return False


def _ingest_in_isolated_session(csv_buffer: Union[bytes, bytearray], filename: str) -> dict:
    """Ejecuta la ingesta fila por fila en una sesión DB propia dentro del hilo trabajador sin duplicar el buffer."""
    with SessionLocal() as thread_db:
        return ingest_csv_bytes_to_db(csv_bytes=csv_buffer, filename=filename, db=thread_db)


@router.get(
    "/train/stats",
    response_model=DatabaseTrainingStatsResponse,
    status_code=status.HTTP_200_OK,
    summary="Consultar estadísticas de registros entrenables en la BD (Autenticado)",
    description=(
        "Retorna el desglose en tiempo real de la tabla `predictions`: cuántos registros entraron por carga CSV, "
        "cuántas predicciones de IA existen, cuántas fueron validadas manualmente por un humano y el total listo "
        "para entrenamiento (`actual_class IS NOT NULL`)."
    ),
)
def get_training_database_stats(
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    row = (
        db.query(
            func.count(Prediction.id).label("total_records"),
            func.sum(case((Prediction.source == "csv_upload", 1), else_=0)).label("csv_records"),
            func.sum(case((Prediction.source == "prediction", 1), else_=0)).label("ai_predictions"),
            func.sum(
                case(
                    ((Prediction.source == "prediction") & (Prediction.actual_class.isnot(None)), 1),
                    else_=0,
                )
            ).label("human_validated_predictions"),
            func.sum(case((Prediction.actual_class.isnot(None), 1), else_=0)).label("trainable_records"),
            func.sum(case((Prediction.actual_class == ">50K", 1), else_=0)).label("trainable_positive"),
            func.sum(case((Prediction.actual_class == "<=50K", 1), else_=0)).label("trainable_negative"),
        )
        .one()
    )

    total_records = int(row.total_records or 0)
    csv_records = int(row.csv_records or 0)
    ai_predictions = int(row.ai_predictions or 0)
    human_validated_predictions = int(row.human_validated_predictions or 0)
    pending_validation_predictions = ai_predictions - human_validated_predictions
    trainable_records = int(row.trainable_records or 0)
    trainable_positive = int(row.trainable_positive or 0)
    trainable_negative = int(row.trainable_negative or 0)

    return DatabaseTrainingStatsResponse(
        total_records=total_records,
        csv_records=csv_records,
        ai_predictions=ai_predictions,
        human_validated_predictions=human_validated_predictions,
        pending_validation_predictions=pending_validation_predictions,
        trainable_records=trainable_records,
        trainable_positive=trainable_positive,
        trainable_negative=trainable_negative,
    )


@router.post(
    "/train/upload",
    response_model=UploadDatasetResponse,
    status_code=status.HTTP_200_OK,
    summary="Cargar CSV fila por fila directamente en la Base de Datos (Autenticado)",
    description=(
        "Procesa el archivo CSV en memoria sin almacenar archivos en disco. Valida cada fila individualmente, "
        "compara contra los registros existentes en la base de datos para descartar duplicados y filas inválidas, "
        "inserta únicamente las filas válidas nuevas en la tabla `predictions` (con `predicted_class = NULL` y "
        "`actual_class = valor real del CSV`) y devuelve el conteo exacto."
    ),
    responses={
        200: {"description": "Archivo analizado fila por fila e ingerido directamente en la base de datos."},
        400: {"description": "Error de formato de archivo, archivo vacío o columnas obligatorias faltantes."},
        401: {"description": "No autorizado. Token Bearer ausente o inválido."},
        413: {"description": "Archivo excede el límite de 50 MB."},
    },
)
async def upload_training_dataset(
    file: UploadFile = File(..., description="Archivo CSV con registros históricos para cargar a la base de datos"),
    user: dict = Depends(get_current_user),
):
    clean_filename = Path(file.filename or "").name.strip()
    if not clean_filename or not clean_filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Formato inválido. Solo se admiten archivos con extensión .csv.",
        )

    if len(clean_filename) > MAX_FILENAME_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El nombre del archivo supera el máximo permitido de {MAX_FILENAME_LENGTH} caracteres.",
        )

    # Qodo Finding #7 y PR #7 #6: Rechazar carga si hay un reentrenamiento activo (en este u otro worker)
    if _is_retraining_lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Hay un proceso de reentrenamiento en ejecución. Espere a que finalice antes de cargar nuevos datos.",
        )

    # Qodo Finding #5 y PR #7 #6: Adquirir locks en-proceso y entre-workers ANTES de leer el archivo en RAM
    async with _is_uploading_lock:
        if _is_retraining_lock.locked():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Hay un proceso de reentrenamiento en ejecución. Espere a que finalice antes de cargar nuevos datos.",
            )

        upload_xp_lock = await asyncio.to_thread(
            _acquire_cross_process_lock, "mlops_upload", PG_UPLOAD_LOCK_KEY, True
        )
        if upload_xp_lock is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No se pudo adquirir el bloqueo de carga CSV entre workers. Intente nuevamente.",
            )
        try:
            retrain_active_elsewhere = await asyncio.to_thread(
                _is_cross_process_lock_held, "mlops_retrain", PG_RETRAIN_LOCK_KEY
            )
            if retrain_active_elsewhere:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Hay un proceso de reentrenamiento en ejecución en otro worker. Espere a que finalice antes de cargar nuevos datos.",
                )

            buffer = bytearray()
            while True:
                chunk = await file.read(CHUNK_SIZE_BYTES)
                if not chunk:
                    break
                buffer.extend(chunk)
                if len(buffer) > MAX_FILE_SIZE_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="El archivo excede el tamaño máximo permitido de 50 MB.",
                    )

            if len(buffer) == 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El archivo proporcionado está vacío (0 bytes).",
                )

            result = await asyncio.to_thread(_ingest_in_isolated_session, buffer, clean_filename)
        finally:
            await asyncio.to_thread(_release_cross_process_lock, upload_xp_lock)

    return UploadDatasetResponse(**result)


@router.post(
    "/retrain",
    response_model=RetrainResponse,
    status_code=status.HTTP_200_OK,
    summary="Ejecutar entrenamiento/reentrenamiento CRISP-ML(Q) desde la Base de Datos (Autenticado)",
    description=(
        "Entrena el modelo leyendo EXCLUSIVAMENTE los registros almacenados en la base de datos que cuentan con "
        "resultado REAL confirmado (`actual_class IS NOT NULL`: filas cargadas desde CSV + predicciones validadas "
        "a mano por un humano). Excluye estrictamente las predicciones sin validación humana y no lee archivos en disco."
    ),
    responses={
        200: {"description": "Pipeline CRISP-ML(Q) completado desde la base de datos."},
        400: {"description": "Datos insuficientes en la base de datos para entrenar."},
        401: {"description": "No autorizado. Token Bearer ausente o inválido."},
        409: {"description": "Ya existe un proceso de reentrenamiento activo."},
        500: {"description": "Error durante el reentrenamiento."},
    },
)
async def trigger_retrain(
    payload: Optional[RetrainRequest] = None,
    user: dict = Depends(get_current_user),
):
    if _is_retraining_lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe un proceso de reentrenamiento en ejecución. Espere a que finalice.",
        )

    # Qodo Finding #7: Impedir que el reentrenamiento comience mientras una ingesta CSV aún no ha hecho commit
    if _is_uploading_lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Hay una carga de dataset CSV en progreso. Espere a que termine antes de iniciar el reentrenamiento.",
        )

    selected_dataset_id = payload.dataset_id if payload else None

    async with _is_retraining_lock:
        if _is_uploading_lock.locked():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Hay una carga de dataset CSV en progreso. Espere a que termine antes de iniciar el reentrenamiento.",
            )

        retrain_xp_lock = await asyncio.to_thread(
            _acquire_cross_process_lock, "mlops_retrain", PG_RETRAIN_LOCK_KEY, False
        )
        if retrain_xp_lock is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ya existe un proceso de reentrenamiento en ejecución en otro worker. Espere a que finalice.",
            )

        try:
            upload_active_elsewhere = await asyncio.to_thread(
                _is_cross_process_lock_held, "mlops_upload", PG_UPLOAD_LOCK_KEY
            )
            if upload_active_elsewhere:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Hay una carga de dataset CSV en progreso en otro worker. Espere a que termine antes de iniciar el reentrenamiento.",
                )

            # 1. Notificar inicio vía WebSocket
            await emit_progress(
                "preprocessing",
                25,
                "Consultando registros con resultado REAL confirmado en la base de datos (sin archivos CSV)...",
            )
            await asyncio.sleep(0.05)

            # 2. Entrenamiento
            await emit_progress(
                "training",
                50,
                "Ajustando clasificador HistGradientBoosting con validación estratificada 80/20...",
            )
            await asyncio.sleep(0.05)

            # 3. Pipeline de reentrenamiento offloaded a worker thread
            result = await asyncio.to_thread(
                run_retrain_pipeline,
                dataset_id=selected_dataset_id,
            )

            # 4. Evaluación y calibración
            await emit_progress(
                "evaluating",
                75,
                f"Evaluando métricas sobre {result.get('training_rows_used', 0)} registros reales y calibrando umbral de costo 3:1...",
            )
            await asyncio.sleep(0.05)

            # 5. Finalización con control de calidad CRISP-ML(Q)
            if result.get("status") in ["rejected", "superseded"]:
                await emit_progress(
                    result["status"],
                    100,
                    result["message"],
                    payload=result,
                )
                return RetrainResponse(
                    status=result["status"],
                    message=result["message"],
                    new_model_version=result["new_model_version"],
                    updated_metrics=result["metrics"],
                    threshold=result.get("threshold", ml_service.threshold),
                    training_rows_used=result.get("training_rows_used"),
                    csv_rows_used=result.get("csv_rows_used"),
                    human_validated_rows_used=result.get("human_validated_rows_used"),
                )

            fallback_notice = ""
            if result.get("metrics", {}).get("used_fallback_threshold"):
                fallback_notice = (
                    " [AVISO: lote reducido — se aplicó umbral de respaldo de costo mínimo; "
                    "Precisión/Recall fuera de meta simultánea 75%/60%]."
                )

            success_msg = (
                f"Nuevo modelo {result['new_model_version']} desplegado con éxito "
                f"({result.get('training_rows_used', 0)} filas reales: "
                f"{result.get('csv_rows_used', 0)} de CSV + {result.get('human_validated_rows_used', 0)} validadas a mano)."
                f"{fallback_notice}"
            )
            await emit_progress("completed", 100, success_msg, payload=result)

            return RetrainResponse(
                status="success",
                message=success_msg,
                new_model_version=result["new_model_version"],
                updated_metrics=result["metrics"],
                threshold=result["threshold"],
                training_rows_used=result.get("training_rows_used"),
                csv_rows_used=result.get("csv_rows_used"),
                human_validated_rows_used=result.get("human_validated_rows_used"),
            )
        except HTTPException:
            raise
        except ValueError as val_err:
            logger.warning(f"Validación de datos en reentrenamiento: {val_err}")
            await emit_progress("error", 0, str(val_err))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(val_err),
            )
        except Exception as e:
            logger.error(f"Fallo en reentrenamiento: {e}")
            await emit_progress("error", 0, f"Error durante el pipeline: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error durante el reentrenamiento: {str(e)}",
            )
        finally:
            await asyncio.to_thread(_release_cross_process_lock, retrain_xp_lock)
