import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import shutil
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
import app.database.connection as db_connection
from app.database.connection import get_db
from app.database.models import ModelRun
from app.schemas.metrics import (
    ActivateModelResponse,
    ConfusionMatrix,
    MetricsDetails,
    ModelMetricsResponse,
    ModelVersionItem,
)
from app.services.auth_service import get_current_user
from app.services.ml_service import ml_service
from app.services.retrain_service import cross_process_publish_lock, emit_progress

router = APIRouter(prefix="", tags=["Métricas y MLOps"])
logger = logging.getLogger("metrics_routes")


def _build_metrics_details(metrics_dict: Dict[str, Any]) -> MetricsDetails:
    cm_data = metrics_dict.get("confusion_matrix", {}) if isinstance(metrics_dict, dict) else {}
    tn = cm_data.get("tn") if "tn" in cm_data else metrics_dict.get("true_negatives", 0)
    fp = cm_data.get("fp") if "fp" in cm_data else metrics_dict.get("false_positives", 0)
    fn = cm_data.get("fn") if "fn" in cm_data else metrics_dict.get("false_negatives", 0)
    tp = cm_data.get("tp") if "tp" in cm_data else metrics_dict.get("true_positives", 0)

    return MetricsDetails(
        mcc=round(float(metrics_dict.get("mcc", 0.0)), 4),
        precision=round(float(metrics_dict.get("precision", 0.0)), 4),
        recall=round(float(metrics_dict.get("recall", 0.0)), 4),
        roc_auc=round(float(metrics_dict.get("roc_auc", 0.0)), 4),
        accuracy=round(float(metrics_dict.get("accuracy", 0.0)), 4),
        f1=round(float(metrics_dict.get("f1", 0.0)), 4) if metrics_dict.get("f1") is not None else None,
        confusion_matrix=ConfusionMatrix(
            tn=int(tn),
            fp=int(fp),
            fn=int(fn),
            tp=int(tp),
        ),
        expected_cost=metrics_dict.get("expected_cost"),
        training_rows_used=metrics_dict.get("training_rows_used"),
        csv_rows_used=metrics_dict.get("csv_rows_used"),
        human_validated_rows_used=metrics_dict.get("human_validated_rows_used"),
        used_fallback_threshold=metrics_dict.get("used_fallback_threshold"),
        meets_pr_targets=metrics_dict.get("meets_pr_targets"),
    )


def _artifact_pair_exists(model_version: str) -> bool:
    m_path = settings.ARTIFACTS_DIR / f"model_{model_version}.joblib"
    meta_path = settings.ARTIFACTS_DIR / f"metadata_{model_version}.json"
    return m_path.exists() and meta_path.exists()


@router.get(
    "/metrics",
    response_model=ModelMetricsResponse,
    status_code=status.HTTP_200_OK,
    summary="Métricas de desempeño del modelo activo en producción",
    description=(
        "### Reporte de Evaluación Metodológica CRISP-ML(Q)\n\n"
        "Retorna en tiempo real los indicadores de calidad del modelo activo en memoria (`ml_service.model_version`), "
        "incluyendo MCC, Precisión, Sensibilidad (Recall), ROC-AUC, Matriz de Confusión y Umbral Calibrado."
    ),
    responses={
        200: {"description": "Reporte de métricas técnicas y parámetros del modelo activo en producción."},
    },
)
def get_model_metrics(response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    ml_service.sync_active_model_if_changed()

    active_run = db.query(ModelRun).filter(ModelRun.model_version == ml_service.model_version).first()
    if not active_run:
        active_run = db.query(ModelRun).filter(ModelRun.is_active == True).order_by(ModelRun.id.desc()).first()
        if active_run and active_run.model_version != ml_service.model_version:
            active_run = None

    if active_run:
        return ModelMetricsResponse(
            model_version=active_run.model_version,
            model_name=active_run.model_name,
            trained_at=active_run.trained_at.isoformat() if hasattr(active_run.trained_at, "isoformat") else str(active_run.trained_at),
            threshold=round(float(active_run.threshold), 4),
            metrics=_build_metrics_details(active_run.metrics or {}),
            parameters=active_run.parameters or {},
        )

    meta = ml_service.get_metrics()
    return ModelMetricsResponse(
        model_version=meta.get("model_version", "v_latest"),
        model_name=meta.get("model_name", "Gradient boosting"),
        trained_at=meta.get("trained_at", ""),
        threshold=round(float(meta.get("threshold", 0.77)), 4),
        metrics=_build_metrics_details(meta.get("metrics", {})),
        parameters=meta.get("parameters", {}),
    )


@router.get(
    "/models",
    response_model=List[ModelVersionItem],
    status_code=status.HTTP_200_OK,
    summary="Listar todas las versiones de modelos entrenadas (Historial MLOps)",
    description=(
        "Retorna todas las versiones registradas en `model_runs` con sus métricas, umbral, fecha de entrenamiento "
        "y disponibilidad de artefacto en disco para permitir alternar entre modelos en vivo."
    ),
)
def list_model_versions(response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    ml_service.sync_active_model_if_changed()
    runs = db.query(ModelRun).order_by(ModelRun.id.desc()).limit(50).all()

    items: List[ModelVersionItem] = []
    for run in runs:
        items.append(
            ModelVersionItem(
                id=run.id,
                model_version=run.model_version,
                model_name=run.model_name,
                trained_at=run.trained_at.isoformat() if hasattr(run.trained_at, "isoformat") else str(run.trained_at),
                threshold=round(float(run.threshold), 4),
                is_active=bool(run.is_active),
                is_serving=(run.model_version == ml_service.model_version),
                can_activate=_artifact_pair_exists(run.model_version),
                metrics=_build_metrics_details(run.metrics or {}),
            )
        )
    return items


def _activate_model_version_sync(model_version: str) -> Dict[str, Any]:
    """
    Ejecuta de forma síncrona (en hilo trabajador vía asyncio.to_thread, Qodo Finding #9)
    el intercambio atómico de modelo activo con compensación explícita de BD ante fallos (Qodo Finding #8).
    """
    ml_service.sync_active_model_if_changed()

    artifacts_dir = settings.ARTIFACTS_DIR
    versioned_model_path = artifacts_dir / f"model_{model_version}.joblib"
    versioned_meta_path = artifacts_dir / f"metadata_{model_version}.json"

    with db_connection.SessionLocal() as probe_db:
        target_exists = probe_db.query(ModelRun).filter(ModelRun.model_version == model_version).first()
        if not target_exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"La versión de modelo '{model_version}' no existe en la base de datos.",
            )

    if not versioned_model_path.exists() or not versioned_meta_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Los artefactos binarios de la versión '{model_version}' no están disponibles en disco (modelo rechazado o purgado).",
        )

    previous_version = ml_service.model_version
    active_version_path = artifacts_dir / "active_version.json"
    latest_model_path = artifacts_dir / "model_latest.joblib"
    latest_meta_path = artifacts_dir / "metadata_latest.json"

    with cross_process_publish_lock(artifacts_dir):
        old_manifest_bytes = active_version_path.read_bytes() if active_version_path.exists() else None
        old_model_bytes = latest_model_path.read_bytes() if latest_model_path.exists() else None
        old_meta_bytes = latest_meta_path.read_bytes() if latest_meta_path.exists() else None

        db_committed = False
        previous_db_active_version = None
        target_threshold = 0.77
        target_metrics_dict: Dict[str, Any] = {}

        tmp_manifest = artifacts_dir / f"active_version_switch_{model_version}_{os.getpid()}.tmp"
        tmp_latest_model = artifacts_dir / f"model_latest_switch_{model_version}_{os.getpid()}.tmp"
        tmp_latest_meta = artifacts_dir / f"metadata_latest_switch_{model_version}_{os.getpid()}.tmp"

        try:
            with db_connection.SessionLocal() as db:
                if db.bind.dialect.name == "postgresql":
                    db.execute(text("SELECT pg_advisory_xact_lock(742198)"))

                prev_active = db.query(ModelRun).filter(ModelRun.is_active == True).order_by(ModelRun.id.desc()).first()
                previous_db_active_version = prev_active.model_version if prev_active else None

                target_run = db.query(ModelRun).filter(ModelRun.model_version == model_version).first()
                if not target_run:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"La versión de modelo '{model_version}' no existe en la base de datos.",
                    )

                target_threshold = float(target_run.threshold)
                target_metrics_dict = dict(target_run.metrics or {})

                # Preparar archivos temporales antes de confirmar en BD para minimizar ventana de fallo
                active_manifest = {
                    "model_version": model_version,
                    "model_file": f"model_{model_version}.joblib",
                    "metadata_file": f"metadata_{model_version}.json",
                    "threshold": target_threshold,
                    "published_at": datetime.now(timezone.utc).isoformat(),
                }
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(active_manifest, f, indent=2)
                shutil.copyfile(versioned_model_path, tmp_latest_model)
                shutil.copyfile(versioned_meta_path, tmp_latest_meta)

                db.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})
                target_run.is_active = True
                db.commit()
                db_committed = True

            # Reemplazo atómico en disco + recarga en memoria
            os.replace(tmp_manifest, active_version_path)
            os.replace(tmp_latest_model, latest_model_path)
            os.replace(tmp_latest_meta, latest_meta_path)

            ml_service.load_active_model(target_version=model_version, raise_on_missing=True)
        except HTTPException:
            raise
        except Exception as err:
            # Limpiar temporales huérfanos
            for tmp_p in (tmp_manifest, tmp_latest_model, tmp_latest_meta):
                try:
                    if tmp_p.exists():
                        tmp_p.unlink()
                except Exception:
                    pass

            # Restaurar archivos previos en disco
            try:
                if old_manifest_bytes is not None:
                    active_version_path.write_bytes(old_manifest_bytes)
                if old_model_bytes is not None:
                    latest_model_path.write_bytes(old_model_bytes)
                if old_meta_bytes is not None:
                    latest_meta_path.write_bytes(old_meta_bytes)
            except Exception as fs_err:
                logger.exception("Error restaurando artefactos tras fallo de cambio de modelo: %s", fs_err)

            # Qodo Finding #8: Si el cambio ya fue confirmado en BD, ejecutar transacción compensatoria explícita
            if db_committed and previous_db_active_version != model_version:
                try:
                    with db_connection.SessionLocal() as comp_db:
                        if comp_db.bind.dialect.name == "postgresql":
                            comp_db.execute(text("SELECT pg_advisory_xact_lock(742198)"))
                        comp_db.query(ModelRun).filter(ModelRun.model_version == model_version).update({"is_active": False})
                        if previous_db_active_version:
                            comp_db.query(ModelRun).filter(
                                ModelRun.model_version == previous_db_active_version
                            ).update({"is_active": True})
                        comp_db.commit()
                    logger.info(
                        "Transacción compensatoria completada: restaurada versión activa previa '%s' en BD.",
                        previous_db_active_version,
                    )
                except Exception as comp_err:
                    logger.exception(
                        "CRÍTICO: Falló la transacción compensatoria al revertir is_active de '%s' hacia '%s': %s",
                        model_version,
                        previous_db_active_version,
                        comp_err,
                    )

            restore_target = previous_db_active_version or previous_version
            ml_service.load_active_model(target_version=restore_target, raise_on_missing=False)
            logger.exception("Error al alternar al modelo '%s': %s", model_version, err)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error interno al activar la versión '{model_version}'. Se preservó el modelo anterior.",
            )

    details = _build_metrics_details(target_metrics_dict)
    msg = f"Modelo alternado en tiempo real: {previous_version} → {model_version} (Umbral θ = {target_threshold:.2f})."
    logger.info(msg)
    return {
        "message": msg,
        "previous_version": previous_version,
        "model_version": model_version,
        "threshold": target_threshold,
        "metrics": details,
    }


@router.post(
    "/models/{model_version}/activate",
    response_model=ActivateModelResponse,
    status_code=status.HTTP_200_OK,
    summary="Alternar / Activar una versión específica de modelo en tiempo real (Autenticado)",
    description=(
        "Realiza un intercambio atómico (Hot-Swap Zero-Downtime) en un hilo trabajador sin bloquear el event loop: "
        "actualiza `is_active` en PostgreSQL con compensación ante fallos, actualiza `active_version.json` para "
        "sincronizar a todos los workers y recarga inmediatamente `ml_service` en memoria."
    ),
    responses={
        200: {"description": "Modelo activado y recargado en memoria exitosamente."},
        401: {"description": "No autorizado. Token Bearer ausente o inválido."},
        404: {"description": "Versión de modelo no encontrada en BD o artefactos no disponibles en disco."},
    },
)
async def activate_model_version(
    model_version: str,
    user: dict = Depends(get_current_user),
):
    result = await asyncio.to_thread(_activate_model_version_sync, model_version)

    await emit_progress(
        "model_switched",
        100,
        result["message"],
        payload={
            "new_model_version": result["model_version"],
            "previous_model_version": result["previous_version"],
            "threshold": result["threshold"],
        },
    )

    return ActivateModelResponse(
        status="success",
        message=result["message"],
        previous_model_version=result["previous_version"],
        active_model_version=result["model_version"],
        threshold=round(float(result["threshold"]), 4),
        metrics=result["metrics"],
    )
