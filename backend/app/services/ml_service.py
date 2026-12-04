from dataclasses import dataclass
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from fastapi import HTTPException, status
import joblib
import pandas as pd
from sqlalchemy.orm import Session
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from app.config import settings
from app.database.models import ModelRun, Prediction
from app.schemas.prediction import PredictionInput, PredictionResponse

logger = logging.getLogger("ml_service")

FALLBACK_RETRY_INTERVAL_SECONDS = 5.0


@dataclass(frozen=True)
class ModelSnapshot:
    """Instantánea inmutable de modelo y metadatos para inferencia atómica (Qodo Finding 13)."""
    model: Any
    metadata: Dict[str, Any]
    model_version: str
    threshold: float
    is_fallback: bool


class MLService:
    """Servicio singleton para inferencia, gestión de modelo en memoria y auditoría."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._snapshot: Optional[ModelSnapshot] = None
        self.requested_version: Optional[str] = None
        self._manifest_mtime_ns: Optional[int] = None
        self._manifest_version: Optional[str] = None
        self._fallback_manifest_mtime_ns: Optional[int] = None
        self._fallback_retry_after: float = 0.0
        self.load_active_model(raise_on_missing=False)

    @property
    def model(self) -> Optional[Any]:
        return self._snapshot.model if self._snapshot else None

    @property
    def metadata(self) -> Dict[str, Any]:
        return self._snapshot.metadata if self._snapshot else {}

    @property
    def model_version(self) -> str:
        return self._snapshot.model_version if self._snapshot else "unknown"

    @model_version.setter
    def model_version(self, value: str) -> None:
        with self._lock:
            if self._snapshot:
                self._snapshot = ModelSnapshot(
                    model=self._snapshot.model,
                    metadata=self._snapshot.metadata,
                    model_version=value,
                    threshold=self._snapshot.threshold,
                    is_fallback=self._snapshot.is_fallback,
                )

    @property
    def threshold(self) -> float:
        return self._snapshot.threshold if self._snapshot else 0.77

    @property
    def is_fallback(self) -> bool:
        return self._snapshot.is_fallback if self._snapshot else False

    @is_fallback.setter
    def is_fallback(self, value: bool) -> None:
        with self._lock:
            if self._snapshot:
                self._snapshot = ModelSnapshot(
                    model=self._snapshot.model,
                    metadata=self._snapshot.metadata,
                    model_version=self._snapshot.model_version,
                    threshold=self._snapshot.threshold,
                    is_fallback=value,
                )

    def load_active_model(
        self,
        target_version: Optional[str] = None,
        raise_on_missing: bool = False,
        expected_manifest_mtime_ns: Optional[int] = None,
        expected_manifest_version: Optional[str] = None,
    ) -> None:
        """Carga en memoria el artefacto binario y los metadatos desde un par atómico inmutable verificado (Qodo Finding 10)."""
        self.requested_version = target_version
        active_version_file = settings.ARTIFACTS_DIR / "active_version.json"

        # Qodo Finding #1 (follow-up): Capturar (mtime, version) del manifiesto ANTES de cargar
        # para no cachear nunca el mtime de un manifiesto más nuevo publicado durante la carga.
        pre_manifest_mtime_ns = expected_manifest_mtime_ns
        pre_manifest_version = expected_manifest_version
        if pre_manifest_mtime_ns is None or pre_manifest_version is None:
            try:
                if active_version_file.exists():
                    pre_manifest_mtime_ns = os.stat(active_version_file).st_mtime_ns
                    with open(active_version_file, "r", encoding="utf-8") as mf:
                        pre_manifest_version = json.load(mf).get("model_version")
            except Exception:
                pre_manifest_mtime_ns = None
                pre_manifest_version = None

        def _try_load_pair(m_cand: Path, meta_cand: Path) -> Optional[Tuple[Any, Dict[str, Any]]]:
            # Ambos archivos deben existir simultáneamente como un par íntegro verificado
            if not m_cand.exists() or not meta_cand.exists():
                return None
            try:
                mod = joblib.load(m_cand)
                with open(meta_cand, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                return mod, meta
            except Exception as err:
                logger.warning(f"Error al verificar/cargar par de artefactos ({m_cand.name}, {meta_cand.name}): {err}")
                return None

        loaded_pair = None
        is_fallback = False

        # 1. Si se solicita una versión objetivo (ej. activa en DB), verificar si existe físicamente en disco
        if target_version:
            m_cand = settings.ARTIFACTS_DIR / f"model_{target_version}.joblib"
            meta_cand = settings.ARTIFACTS_DIR / f"metadata_{target_version}.json"
            loaded_pair = _try_load_pair(m_cand, meta_cand)
            if loaded_pair:
                logger.info(f"Cargando versión activa objetivo desde disco: {target_version}")
            else:
                is_fallback = True
                logger.warning(
                    f"Versión solicitada '{target_version}' no encontrada o par incompleto en disco. "
                    "Activando modo degradado de respaldo (fallback) sin sobrescribir la versión activa de la base de datos."
                )

        # 2. Si no, consultar el manifiesto atómico active_version.json
        if loaded_pair is None and active_version_file.exists():
            try:
                with open(active_version_file, "r", encoding="utf-8") as f:
                    v_data = json.load(f)
                v = v_data.get("model_version")
                m_cand = settings.ARTIFACTS_DIR / v_data.get("model_file", f"model_{v}.joblib")
                meta_cand = settings.ARTIFACTS_DIR / v_data.get("metadata_file", f"metadata_{v}.json")
                loaded_pair = _try_load_pair(m_cand, meta_cand)
                if loaded_pair:
                    logger.info(f"Cargando versión activa atómica: {v}")
            except Exception as err:
                logger.warning(f"Aviso al consultar active_version.json: {err}")

        # 3. Fallback a artefactos genéricos latest si el par es completo y válido
        if loaded_pair is None:
            latest_m = settings.ARTIFACTS_DIR / "model_latest.joblib"
            latest_meta = settings.ARTIFACTS_DIR / "metadata_latest.json"
            loaded_pair = _try_load_pair(latest_m, latest_meta)
            if loaded_pair and target_version:
                is_fallback = True

        if loaded_pair is None:
            logger.warning("No se encontró ningún par completo y verificado de modelo y metadatos. Servicio en espera.")
            if raise_on_missing:
                raise FileNotFoundError("No se encontró un par verificado de modelo (.joblib) y metadatos (.json).")
            with self._lock:
                self._snapshot = None
            return

        loaded_model, loaded_meta = loaded_pair
        version = loaded_meta.get("model_version", "unknown")
        threshold = float(loaded_meta.get("threshold", 0.77))
        if target_version and version != target_version:
            is_fallback = True

        new_snapshot = ModelSnapshot(
            model=loaded_model,
            metadata=loaded_meta,
            model_version=version,
            threshold=threshold,
            is_fallback=is_fallback,
        )

        # Verificar después de la carga si active_version.json sigue intacto y coincide con `version`
        post_manifest_mtime_ns: Optional[int] = None
        try:
            if active_version_file.exists():
                post_manifest_mtime_ns = os.stat(active_version_file).st_mtime_ns
        except OSError:
            post_manifest_mtime_ns = None

        manifest_matches_loaded = (
            not is_fallback
            and pre_manifest_mtime_ns is not None
            and post_manifest_mtime_ns == pre_manifest_mtime_ns
            and pre_manifest_version == version
        )

        with self._lock:
            self._snapshot = new_snapshot
            if manifest_matches_loaded:
                self._manifest_mtime_ns = pre_manifest_mtime_ns
                self._manifest_version = version
                self._fallback_manifest_mtime_ns = None
                self._fallback_retry_after = 0.0
            else:
                # Dejar mtime sin cachear si otro worker publicó un manifiesto nuevo durante la carga
                self._manifest_mtime_ns = None
                self._manifest_version = None

        logger.info(
            f"Metadatos y modelo publicados atómicamente. Versión: {version}, Umbral Calibrado: {threshold:.4f} "
            f"(Fallback: {is_fallback})"
        )

    def sync_active_model_if_changed(self) -> bool:
        """
        Sincronización multi-worker segura frente a publicaciones concurrentes y fallbacks (Qodo Finding #1):
        - Ruta rápida O(1) con stat(active_version.json), incluyendo backoff acotado cuando
          el manifiesto apunta a un artefacto ausente para no recargar 3x en cada petición.
        - Ruta lenta serializada con `_sync_lock`: reintenta inmediatamente SOLO si el manifiesto
          cambió durante la lectura o carga; si el manifiesto no cambió y cayó en fallback,
          registra backoff permitiendo recuperación inmediata ante un nuevo manifiesto o periódica si reaparece el archivo.
        """
        active_version_file = settings.ARTIFACTS_DIR / "active_version.json"
        try:
            fast_mtime_ns = os.stat(active_version_file).st_mtime_ns
        except OSError:
            return False

        snap = self._snapshot
        if snap is not None and self._manifest_mtime_ns == fast_mtime_ns:
            return False
        if (
            snap is not None
            and snap.is_fallback
            and self._fallback_manifest_mtime_ns == fast_mtime_ns
            and time.monotonic() < self._fallback_retry_after
        ):
            return False

        reloaded_any = False
        with self._sync_lock:
            for _ in range(3):
                try:
                    observed_mtime_ns = os.stat(active_version_file).st_mtime_ns
                except OSError:
                    return reloaded_any

                snap = self._snapshot
                if snap is not None and self._manifest_mtime_ns == observed_mtime_ns:
                    return reloaded_any
                if (
                    snap is not None
                    and snap.is_fallback
                    and self._fallback_manifest_mtime_ns == observed_mtime_ns
                    and time.monotonic() < self._fallback_retry_after
                ):
                    return reloaded_any

                try:
                    with open(active_version_file, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                    manifest_version = manifest.get("model_version")
                    after_read_mtime_ns = os.stat(active_version_file).st_mtime_ns
                except Exception as exc:
                    logger.warning(f"No se pudo leer active_version.json durante sincronización multi-worker: {exc}")
                    return reloaded_any

                # Si el manifiesto cambió mientras lo leíamos, reintentar para leer la versión consistente
                if after_read_mtime_ns != observed_mtime_ns:
                    continue

                if not manifest_version:
                    return reloaded_any

                if snap is not None and snap.model_version == manifest_version and not snap.is_fallback:
                    with self._lock:
                        self._manifest_mtime_ns = observed_mtime_ns
                        self._manifest_version = manifest_version
                        self._fallback_manifest_mtime_ns = None
                        self._fallback_retry_after = 0.0
                    return reloaded_any

                logger.info(
                    f"Detectado cambio de versión activa publicado por otro worker "
                    f"('{snap.model_version if snap else None}' → '{manifest_version}'). Recargando instantánea..."
                )
                self.load_active_model(
                    target_version=manifest_version,
                    raise_on_missing=False,
                    expected_manifest_mtime_ns=observed_mtime_ns,
                    expected_manifest_version=manifest_version,
                )
                reloaded_any = True

                # 1. Sincronización exacta completada
                if self._manifest_mtime_ns == observed_mtime_ns:
                    return True

                # 2. Distinguir cambio real del manifiesto durante la carga vs artefacto objetivo ausente (fallback)
                try:
                    post_load_mtime_ns = os.stat(active_version_file).st_mtime_ns
                except OSError:
                    return reloaded_any

                if post_load_mtime_ns != observed_mtime_ns:
                    # Otro worker publicó un manifiesto más reciente durante la carga -> reintentar inmediatamente
                    continue

                # El manifiesto NO cambió, pero el artefacto objetivo no estaba disponible (modo fallback):
                # aplicar backoff para servir el respaldo en memoria sin recargar 3x en cada petición.
                if self._snapshot is not None and self._snapshot.is_fallback:
                    with self._lock:
                        self._fallback_manifest_mtime_ns = observed_mtime_ns
                        self._fallback_retry_after = time.monotonic() + FALLBACK_RETRY_INTERVAL_SECONDS
                return reloaded_any

        return reloaded_any

    def predict(self, input_data: PredictionInput, db: Optional[Session] = None) -> PredictionResponse:
        """Ejecuta inferencia en tiempo real leyendo una instantánea inmutable consistente (Qodo Finding 13)."""
        self.sync_active_model_if_changed()
        snapshot = self._snapshot
        if snapshot is None or snapshot.model is None:
            self.load_active_model(raise_on_missing=False)
            snapshot = self._snapshot
            if snapshot is None or snapshot.model is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="El modelo de inferencia no está disponible en este momento. Por favor ejecute el reentrenamiento para inicializarlo.",
                )

        data_dict = input_data.to_inference_dict()
        df = pd.DataFrame([data_dict])

        # Medición rigurosa de latencia usando la instantánea inmutable
        start_time = time.perf_counter()
        proba_matrix = snapshot.model.predict_proba(df)
        end_time = time.perf_counter()
        latency_ms = round((end_time - start_time) * 1000, 2)

        # Probabilidad de clase positiva (>50K)
        probability = float(proba_matrix[0, 1])
        predicted_class = ">50K" if probability >= snapshot.threshold else "<=50K"

        # Recomendación comercial según resultado
        if predicted_class == ">50K":
            recommendation = "Califica para producto de crédito de alto monto (Perfil Solvente con ingresos superiores a $50K USD)."
        else:
            recommendation = "No califica para producto de crédito de alto monto (Riesgo crediticio elevado o ingresos inferiores al umbral)."

        # Persistir auditoría en base de datos si la sesión está disponible
        prediction_id = None
        if db is not None:
            # 1. Asegurar registro de ModelRun ante recuperación post-caída de BD (Qodo Findings 1 y 2)
            try:
                run_exists = db.query(ModelRun).filter(ModelRun.model_version == snapshot.model_version).first()
                if not run_exists:
                    logger.info(f"Auto-recuperando registro de model_version '{snapshot.model_version}' en base de datos...")
                    raw_m = snapshot.metadata.get("metrics", {})
                    cm = raw_m.get("confusion_matrix", {})
                    tn = cm.get("tn") if "tn" in cm else raw_m.get("true_negatives", 0)
                    fp = cm.get("fp") if "fp" in cm else raw_m.get("false_positives", 0)
                    fn = cm.get("fn") if "fn" in cm else raw_m.get("false_negatives", 0)
                    tp = cm.get("tp") if "tp" in cm else raw_m.get("true_positives", 0)
                    normalized_metrics = {
                        **raw_m,
                        "confusion_matrix": {"tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp)},
                    }

                    # Serializar la recuperación contra otras transiciones de modelo activo en BD
                    if db.bind.dialect.name == "postgresql":
                        db.execute(text("SELECT pg_advisory_xact_lock(742198)"))

                    is_active_for_recovery = False
                    if not snapshot.is_fallback:
                        active_exists = db.query(ModelRun).filter(ModelRun.is_active == True).first()
                        if not active_exists or active_exists.model_version == snapshot.model_version:
                            is_active_for_recovery = True

                    try:
                        with db.begin_nested():
                            new_run = ModelRun(
                                model_version=snapshot.model_version,
                                model_name=snapshot.metadata.get("model_name", "HistGradientBoostingClassifier"),
                                threshold=snapshot.threshold,
                                metrics=normalized_metrics,
                                parameters=snapshot.metadata.get("parameters", {}),
                                is_active=is_active_for_recovery,
                            )
                            db.add(new_run)
                            db.flush()
                        db.commit()
                    except IntegrityError:
                        db.rollback()
                        logger.warning(
                            f"Conflicto de modelo activo único al registrar '{snapshot.model_version}'. "
                            "Reintentando registro como inactivo para preservar el modelo activo vigente..."
                        )
                        run_after_rollback = db.query(ModelRun).filter(ModelRun.model_version == snapshot.model_version).first()
                        if not run_after_rollback:
                            fallback_run = ModelRun(
                                model_version=snapshot.model_version,
                                model_name=snapshot.metadata.get("model_name", "HistGradientBoostingClassifier"),
                                threshold=snapshot.threshold,
                                metrics=normalized_metrics,
                                parameters=snapshot.metadata.get("parameters", {}),
                                is_active=False,
                            )
                            db.add(fallback_run)
                            db.commit()
            except Exception as auto_rec_err:
                db.rollback()
                logger.warning(f"Aviso en verificación/auto-recuperación de ModelRun: {auto_rec_err}")

            # 2. Persistir predicción (IA genera predicted_class; actual_class nace NULL hasta validación humana)
            try:
                db_record = Prediction(
                    model_version=snapshot.model_version,
                    input_data=data_dict,
                    predicted_class=predicted_class,
                    actual_class=None,
                    probability=round(probability, 4),
                    latency_ms=latency_ms,
                    source="prediction",
                    row_hash=None,
                )
                db.add(db_record)
                db.commit()
                db.refresh(db_record)
                prediction_id = db_record.id
                logger.info(f"Predicción registrada en DB con ID: {prediction_id} (Clase: {predicted_class}, P={probability:.4f})")
            except Exception as e:
                db.rollback()
                logger.error(f"Error al persistir auditoría de predicción en DB: {e}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Fallo al persistir la auditoría de predicción en la base de datos: {str(e)}",
                )

        return PredictionResponse(
            predicted_class=predicted_class,
            probability=round(probability, 4),
            threshold_applied=round(snapshot.threshold, 4),
            latency_ms=latency_ms,
            model_version=snapshot.model_version,
            recommendation=recommendation,
            prediction_id=prediction_id,
        )

    def get_metrics(self) -> Dict[str, Any]:
        """Retorna las métricas y configuración del modelo activo."""
        self.sync_active_model_if_changed()
        if not self.metadata:
            self.load_active_model(raise_on_missing=False)
        if not self.metadata:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Los metadatos del modelo no están disponibles. Se requiere entrenar un modelo primero.",
            )
        return self.metadata


ml_service = MLService()
