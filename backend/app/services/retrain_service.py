import contextlib
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any, Dict, Optional
import uuid
import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    matthews_corrcoef,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sqlalchemy import func, text
from app.config import settings
from app.database.connection import SessionLocal
from app.database.models import ModelRun, Prediction, TrainingDataset
from app.services.dataset_ingestion_service import (
    MAX_TOTAL_VALIDATED_ROWS,
    normalize_column_name,
)
from app.services.ml_service import ml_service
from app.services.websocket_manager import ws_manager

logger = logging.getLogger("retrain_service")

THRESHOLD_GRID = np.linspace(0.05, 0.95, 181)


async def emit_progress(stage: str, progress: int, message: str, payload: Optional[Dict[str, Any]] = None):
    """Emite un evento de progreso tanto por logs como por WebSocket."""
    logger.info(f"[{stage.upper()}] ({progress}%): {message}")
    event = {
        "stage": stage,
        "progress": progress,
        "message": message,
        "payload": payload or {},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    await ws_manager.broadcast(event)


# Bloqueo global de concurrencia para reentrenamiento (Qodo Finding 6)
_retrain_pipeline_lock = threading.Lock()
MAX_CATEGORICAL_CARDINALITY = 100


@contextlib.contextmanager
def cross_process_publish_lock(artifacts_dir: Path):
    """Bloqueo a nivel de proceso (cross-process) para coordinar la publicación atómica entre workers (Qodo Finding 2)."""
    lock_file = artifacts_dir / ".publish.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_file, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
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
        try:
            f.close()
        except Exception:
            pass


def _load_validated_training_dataframe_from_db():
    """
    Carga EXCLUSIVAMENTE desde la base de datos los registros con resultado REAL confirmado
    (actual_class IS NOT NULL).
    Incluye:
      - Registros cargados desde CSV (source = 'csv_upload', actual_class poblado, predicted_class = NULL).
      - Predicciones de IA que un humano validó a mano (source = 'prediction', actual_class poblado).
    Excluye estrictamente:
      - Predicciones generadas por la IA sin validación humana (actual_class IS NULL).
    """
    with SessionLocal() as db_session:
        # Qodo Findings #5 y #4: Acotar memoria seleccionando las validaciones más recientes por validated_at
        # (con desempate determinístico por id DESC) para no descartar predicciones antiguas validadas hoy.
        rows = (
            db_session.query(Prediction.input_data, Prediction.actual_class, Prediction.source)
            .filter(Prediction.actual_class.isnot(None))
            .order_by(func.coalesce(Prediction.validated_at, Prediction.created_at).desc(), Prediction.id.desc())
            .limit(MAX_TOTAL_VALIDATED_ROWS + 1)
            .all()
        )

    if len(rows) > MAX_TOTAL_VALIDATED_ROWS:
        logger.warning(
            f"La base de datos supera el presupuesto en memoria ({MAX_TOTAL_VALIDATED_ROWS:,} registros validados). "
            f"Se entrenará utilizando los {MAX_TOTAL_VALIDATED_ROWS:,} registros validados más recientes."
        )
        rows = rows[:MAX_TOTAL_VALIDATED_ROWS]

    if not rows:
        raise ValueError(
            "No existen registros con resultado REAL validado en la base de datos. "
            "Cargue un archivo CSV desde la interfaz o valide manualmente predicciones en el Historial antes de entrenar."
        )

    feature_rows = []
    targets = []
    csv_rows_used = 0
    human_validated_rows_used = 0

    for input_data, actual_class, source in rows:
        if not isinstance(input_data, dict):
            continue
        cleaned_label = str(actual_class).strip().rstrip(".")
        if cleaned_label not in (">50K", "<=50K"):
            continue
        feature_rows.append(input_data)
        targets.append(cleaned_label)
        if source == "csv_upload":
            csv_rows_used += 1
        else:
            human_validated_rows_used += 1

    if len(feature_rows) < 10:
        raise ValueError(
            f"La base de datos contiene solo {len(feature_rows)} registros con resultado REAL validado. "
            "Se requieren al menos 10 registros validados (y mínimo 5 por cada clase '>50K' y '<=50K') para entrenar."
        )

    df = pd.DataFrame(feature_rows)
    df.columns = [normalize_column_name(c) for c in df.columns]
    target_series = pd.Series(targets, name="income")

    counts = target_series.value_counts()
    if counts.get(">50K", 0) < 5 or counts.get("<=50K", 0) < 5:
        raise ValueError(
            f"Distribución insuficiente en la base de datos: '>50K'={int(counts.get('>50K', 0))}, "
            f"'<=50K'={int(counts.get('<=50K', 0))}. Cada clase requiere al menos 5 registros validados para división estratificada."
        )

    return df, target_series, len(feature_rows), csv_rows_used, human_validated_rows_used


def run_retrain_pipeline(csv_path: Optional[Path] = None, dataset_id: Optional[int] = None) -> Dict[str, Any]:
    """
    Ejecuta el pipeline de reentrenamiento CRISP-ML(Q) leyendo EXCLUSIVAMENTE desde la base de datos
    (tabla `predictions` donde `actual_class IS NOT NULL`, sin depender de archivos CSV en disco).
    Implementa control de concurrencia, límites de cardinalidad, compuerta de calidad y publicación atómica.
    """
    acquired = _retrain_pipeline_lock.acquire(blocking=False)
    if not acquired:
        raise RuntimeError("Ya existe un proceso de reentrenamiento ejecutándose concurrentemente.")

    training_started_at = datetime.now(timezone.utc)
    try:
        # 1. Ingesta exclusivamente desde la Base de Datos (solo filas con resultado REAL validado)
        logger.info("Consultando registros con resultado REAL validado desde la base de datos (sin archivos CSV)...")
        X, target_series, training_rows_used, csv_rows_used, human_validated_rows_used = _load_validated_training_dataframe_from_db()
        logger.info(
            f"Dataset cargado desde BD: {training_rows_used} filas entrenables "
            f"({csv_rows_used} de carga CSV + {human_validated_rows_used} predicciones validadas manualmente)."
        )

        y = (target_series == ">50K").astype(int)

        # Filtrar columnas no predictivas si existieran
        for col_to_drop in ["fnlwgt", "education"]:
            if col_to_drop in X.columns:
                X = X.drop(columns=[col_to_drop])

        numeric_cols = ["age", "education_num", "capital_gain", "capital_loss", "hours_per_week"]
        categorical_cols = ["workclass", "marital_status", "occupation", "relationship", "race", "sex", "native_country"]

        # Asegurar columnas requeridas y normalización
        for col in numeric_cols:
            if col not in X.columns:
                X[col] = 0.0
            X[col] = pd.to_numeric(X[col], errors="coerce").fillna(0.0)

        for col in categorical_cols:
            if col not in X.columns:
                X[col] = "Unknown"
            X[col] = X[col].astype(str).str.strip().replace({"?": "Unknown", "": "Unknown"})
            cardinality = X[col].nunique()
            if cardinality > MAX_CATEGORICAL_CARDINALITY:
                raise ValueError(
                    f"La columna categórica '{col}' supera la cardinalidad máxima permitida ({MAX_CATEGORICAL_CARDINALITY}). "
                    f"Detectados: {cardinality}."
                )

        X = X[numeric_cols + categorical_cols]

        # 2. División estratificada 80/20
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=0.20, random_state=42, stratify=y
        )

        # 3. Preprocesamiento y Modelo
        preprocessor = ColumnTransformer(
            transformers=[
                ("num", StandardScaler(), numeric_cols),
                ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False), categorical_cols),
            ]
        )

        model_pipeline = Pipeline(
            steps=[
                ("preprocessor", preprocessor),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        random_state=42,
                        max_iter=200,
                        learning_rate=0.1,
                        max_depth=10,
                        l2_regularization=1.5,
                    ),
                ),
            ]
        )

        model_pipeline.fit(X_train, y_train)

        # 4. Evaluación y Calibración de Umbral sobre THRESHOLD_GRID (181 cortes)
        y_proba = model_pipeline.predict_proba(X_test)[:, 1]

        feasible_thresholds = []
        best_threshold = 0.77
        min_cost = float("inf")
        min_cost_thresholds = []

        # Respaldo global: menor costo asimétrico con MCC >= 0.50 si un lote pequeño no alcanza p>=0.75 & r>=0.60 simultáneos
        fallback_min_cost = float("inf")
        fallback_cost_thresholds = []

        for t in THRESHOLD_GRID:
            y_pred = (y_proba >= t).astype(int)
            p = precision_score(y_test, y_pred, zero_division=0)
            r = recall_score(y_test, y_pred, zero_division=0)
            tn, fp, fn, tp = confusion_matrix(y_test, y_pred, labels=[0, 1]).ravel()
            cost = 3.0 * fp + 1.0 * fn
            t_rounded = round(float(t), 4)
            if p >= 0.75 and r >= 0.60:
                feasible_thresholds.append(t_rounded)
                if cost < min_cost:
                    min_cost = cost
                    min_cost_thresholds = [t_rounded]
                elif cost == min_cost:
                    min_cost_thresholds.append(t_rounded)
            else:
                cur_mcc = float(matthews_corrcoef(y_test, y_pred))
                if cur_mcc >= 0.50:
                    if cost < fallback_min_cost:
                        fallback_min_cost = cost
                        fallback_cost_thresholds = [t_rounded]
                    elif cost == fallback_min_cost:
                        fallback_cost_thresholds.append(t_rounded)

        used_fallback_threshold = False
        if min_cost_thresholds:
            # Ante empate en costo mínimo, seleccionar la mediana para máxima estabilidad
            best_threshold = round(float(np.median(min_cost_thresholds)), 4)
        elif fallback_cost_thresholds:
            best_threshold = round(float(np.median(fallback_cost_thresholds)), 4)
            used_fallback_threshold = True

        robust_threshold = float(best_threshold)

        # Métricas finales en test con umbral calibrado
        y_final = (y_proba >= robust_threshold).astype(int)
        tn, fp, fn, tp = confusion_matrix(y_test, y_final, labels=[0, 1]).ravel()
        mcc_val = float(matthews_corrcoef(y_test, y_final))
        prec_val = float(precision_score(y_test, y_final, zero_division=0))
        rec_val = float(recall_score(y_test, y_final, zero_division=0))
        acc_val = float(accuracy_score(y_test, y_final))
        roc_val = float(roc_auc_score(y_test, y_proba))
        meets_pr_targets = bool(prec_val >= 0.75 and rec_val >= 0.60)

        # ID de versión único resistente a colisiones concurrentes (Qodo Finding 6)
        new_version = f"v{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        artifacts_dir = settings.ARTIFACTS_DIR
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        versioned_model_path = artifacts_dir / f"model_{new_version}.joblib"
        versioned_meta_path = artifacts_dir / f"metadata_{new_version}.json"
        latest_model_path = artifacts_dir / "model_latest.joblib"
        latest_meta_path = artifacts_dir / "metadata_latest.json"

        metrics_payload = {
            "threshold": robust_threshold,
            "mcc": round(mcc_val, 4),
            "precision": round(prec_val, 4),
            "recall": round(rec_val, 4),
            "roc_auc": round(roc_val, 4),
            "accuracy": round(acc_val, 4),
            "confusion_matrix": {
                "tn": int(tn),
                "fp": int(fp),
                "fn": int(fn),
                "tp": int(tp),
            },
            "expected_cost": float(3.0 * fp + 1.0 * fn),
            "training_rows_used": training_rows_used,
            "csv_rows_used": csv_rows_used,
            "human_validated_rows_used": human_validated_rows_used,
            "used_fallback_threshold": used_fallback_threshold,
            "meets_pr_targets": meets_pr_targets,
        }

        # Control de calidad CRISP-ML(Q) (Qodo Finding #10):
        # Exigir umbral calibrado válido (factible o respaldo explícito con MCC >= 0.50) y ROC-AUC >= 0.85.
        # Si se empleó umbral de respaldo (lote reducido sin punto simultáneo P>=75% & R>=60%), emitir aviso explícito.
        quality_passed = bool(
            (min_cost_thresholds or fallback_cost_thresholds)
            and mcc_val >= 0.50
            and roc_val >= 0.85
        )
        if quality_passed and used_fallback_threshold:
            logger.warning(
                f"AVISO CRISP-ML(Q) en candidato '{new_version}': se promovió con umbral de respaldo "
                f"(θ={robust_threshold:.4f}) porque el lote ({training_rows_used} filas) no alcanzó "
                f"simultáneamente Precisión>=75% y Recall>=60% (obtenido: Prec={prec_val:.4f}, Rec={rec_val:.4f}, "
                f"MCC={mcc_val:.4f}, ROC-AUC={roc_val:.4f})."
            )

        if not quality_passed:
            logger.warning(
                f"El modelo candidato '{new_version}' no superó las metas mínimas de calidad CRISP-ML(Q) "
                f"(MCC: {mcc_val:.4f}, Feasible Thresholds: {len(feasible_thresholds)}, ROC-AUC: {roc_val:.4f}). "
                "No se promoverá a producción para preservar la estabilidad del scoring."
            )
            try:
                with SessionLocal() as db_session:
                    rejected_run = ModelRun(
                        model_version=new_version,
                        model_name="HistGradientBoostingClassifier",
                        threshold=robust_threshold,
                        metrics=metrics_payload,
                        parameters={
                            "max_iter": 200,
                            "learning_rate": 0.1,
                            "max_depth": 10,
                            "l2_regularization": 1.5,
                            "random_state": 42,
                            "training_source": "database_actual_class_only",
                        },
                        is_active=False,
                    )
                    db_session.add(rejected_run)
                    if dataset_id is not None:
                        dataset_record = db_session.query(TrainingDataset).filter(TrainingDataset.id == dataset_id).first()
                        if dataset_record:
                            dataset_record.status = "processed"
                    db_session.commit()
            except Exception as db_err:
                logger.warning(f"Aviso registrando candidato rechazado en base de datos: {db_err}")

            return {
                "status": "rejected",
                "message": (
                    f"Reentrenamiento con {training_rows_used} registros reales de BD completado, pero el candidato '{new_version}' "
                    f"fue RECHAZADO por no superar las metas mínimas CRISP-ML(Q) (MCC={mcc_val:.4f}, ROC-AUC={roc_val:.4f}). "
                    f"Se mantiene activo el modelo ({ml_service.model_version})."
                ),
                "new_model_version": ml_service.model_version,
                "candidate_version": new_version,
                "threshold": ml_service.threshold,
                "metrics": metrics_payload,
                "training_rows_used": training_rows_used,
                "csv_rows_used": csv_rows_used,
                "human_validated_rows_used": human_validated_rows_used,
            }

        # 5. Serialización en staging si superó las metas de calidad
        joblib.dump(model_pipeline, versioned_model_path)

        metadata = {
            "model_version": new_version,
            "model_name": "Gradient boosting (HistGradientBoostingClassifier)",
            "trained_at": datetime.now(timezone.utc).isoformat(),
            "threshold": robust_threshold,
            "positive_label": ">50K",
            "negative_label": "<=50K",
            "numeric_columns": numeric_cols,
            "categorical_columns": categorical_cols,
            "metrics": metrics_payload,
            "parameters": {
                "max_iter": 200,
                "learning_rate": 0.1,
                "max_depth": 10,
                "l2_regularization": 1.5,
                "random_state": 42,
                "training_source": "database_actual_class_only",
            },
            "sklearn_version": "1.9.1",
            "random_state": 42,
            "cost_fp": 3.0,
            "cost_fn": 1.0,
        }

        with open(versioned_meta_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)

        # 6 y 7. Publicación atómica coordinada con protección ante fallos y bloqueo entre procesos
        with cross_process_publish_lock(artifacts_dir):
            active_manifest = {
                "model_version": new_version,
                "model_file": f"model_{new_version}.joblib",
                "metadata_file": f"metadata_{new_version}.json",
                "threshold": robust_threshold,
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
            tmp_manifest_path = artifacts_dir / f"active_version_{new_version}.tmp"
            with open(tmp_manifest_path, "w", encoding="utf-8") as f:
                json.dump(active_manifest, f, indent=2)

            active_version_path = artifacts_dir / "active_version.json"

            old_manifest_bytes: Optional[bytes] = active_version_path.read_bytes() if active_version_path.exists() else None
            old_model_latest_bytes: Optional[bytes] = latest_model_path.read_bytes() if latest_model_path.exists() else None
            old_meta_latest_bytes: Optional[bytes] = latest_meta_path.read_bytes() if latest_meta_path.exists() else None

            with SessionLocal() as check_session:
                prev_run = check_session.query(ModelRun).filter(ModelRun.is_active == True).order_by(ModelRun.id.desc()).first()
                previous_active_version = prev_run.model_version if prev_run else ml_service.model_version

                latest_active_run = check_session.query(ModelRun).filter(ModelRun.is_active == True).order_by(ModelRun.id.desc()).first()
                if latest_active_run and latest_active_run.created_at:
                    created_at_utc = (
                        latest_active_run.created_at.replace(tzinfo=timezone.utc)
                        if latest_active_run.created_at.tzinfo is None
                        else latest_active_run.created_at
                    )
                    if created_at_utc > training_started_at:
                        logger.warning(
                            f"Existe una versión activa más reciente ({latest_active_run.model_version}) "
                            f"activada en {created_at_utc}. Abortando promoción de {new_version}."
                        )
                        if tmp_manifest_path.exists():
                            tmp_manifest_path.unlink()
                        return {
                            "status": "superseded",
                            "message": f"El modelo candidato '{new_version}' fue superado por una versión más reciente activa ({latest_active_run.model_version}).",
                            "new_model_version": latest_active_run.model_version,
                            "threshold": latest_active_run.threshold,
                            "metrics": latest_active_run.metrics or metrics_payload,
                            "training_rows_used": training_rows_used,
                            "csv_rows_used": csv_rows_used,
                            "human_validated_rows_used": human_validated_rows_used,
                        }

            db_committed = False
            prior_dataset_status: Optional[str] = None
            try:
                with SessionLocal() as db_session:
                    if db_session.bind.dialect.name == "postgresql":
                        db_session.execute(text("SELECT pg_advisory_xact_lock(742198)"))

                    db_session.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})
                    new_run = ModelRun(
                        model_version=new_version,
                        model_name=metadata["model_name"],
                        threshold=robust_threshold,
                        metrics=metrics_payload,
                        parameters=metadata["parameters"],
                        is_active=True,
                    )
                    db_session.add(new_run)
                    if dataset_id is not None:
                        dataset_record = db_session.query(TrainingDataset).filter(TrainingDataset.id == dataset_id).first()
                        if dataset_record:
                            prior_dataset_status = dataset_record.status
                            dataset_record.status = "processed"
                    db_session.commit()
                    db_committed = True
                    logger.info(f"Nuevo modelo registrado y activado exitosamente en base de datos: {new_version}")

                os.replace(tmp_manifest_path, active_version_path)
                shutil.copyfile(versioned_model_path, latest_model_path)
                shutil.copyfile(versioned_meta_path, latest_meta_path)

                ml_service.load_active_model(target_version=new_version, raise_on_missing=True)

            except Exception as pub_err:
                logger.error(f"Error durante la publicación de la versión {new_version}: {pub_err}")
                if tmp_manifest_path.exists():
                    try:
                        tmp_manifest_path.unlink()
                    except Exception:
                        pass

                for cand_file in [versioned_model_path, versioned_meta_path]:
                    if cand_file.exists():
                        try:
                            cand_file.unlink()
                        except Exception:
                            pass

                compensation_failed = False
                if db_committed:
                    try:
                        with SessionLocal() as comp_session:
                            comp_session.query(ModelRun).filter(ModelRun.model_version == new_version).update({"is_active": False})
                            if previous_active_version:
                                comp_session.query(ModelRun).filter(ModelRun.model_version == previous_active_version).update({"is_active": True})
                            if dataset_id is not None and prior_dataset_status is not None:
                                comp_ds = comp_session.query(TrainingDataset).filter(TrainingDataset.id == dataset_id).first()
                                if comp_ds:
                                    comp_ds.status = prior_dataset_status
                            comp_session.commit()
                    except Exception as comp_err:
                        compensation_failed = True
                        logger.critical(f"Fallo crítico en compensación de base de datos tras error de publicación: {comp_err}")

                if compensation_failed:
                    ml_service.is_fallback = True
                    raise RuntimeError(
                        f"Fallo crítico irresoluble: falló la compensación en base de datos para la versión {new_version}."
                    )

                if old_manifest_bytes is not None:
                    active_version_path.write_bytes(old_manifest_bytes)
                elif active_version_path.exists():
                    try:
                        active_version_path.unlink()
                    except Exception:
                        pass

                if old_model_latest_bytes is not None:
                    latest_model_path.write_bytes(old_model_latest_bytes)
                elif latest_model_path.exists():
                    try:
                        latest_model_path.unlink()
                    except Exception:
                        pass

                if old_meta_latest_bytes is not None:
                    latest_meta_path.write_bytes(old_meta_latest_bytes)
                elif latest_meta_path.exists():
                    try:
                        latest_meta_path.unlink()
                    except Exception:
                        pass

                ml_service.load_active_model(target_version=previous_active_version)
                raise RuntimeError(f"Fallo al publicar y registrar modelo en producción: {pub_err}")

        return {
            "status": "success",
            "new_model_version": new_version,
            "threshold": robust_threshold,
            "metrics": metrics_payload,
            "training_rows_used": training_rows_used,
            "csv_rows_used": csv_rows_used,
            "human_validated_rows_used": human_validated_rows_used,
        }
    finally:
        _retrain_pipeline_lock.release()
