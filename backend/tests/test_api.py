import atexit
import io
import json
import os
import sys
import shutil
import tempfile
from pathlib import Path
import unittest

# Asegurar backend en PYTHONPATH
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Cargar variables de .env antes de capturar el estado original del entorno (Qodo Finding 1)
from dotenv import load_dotenv
load_dotenv(BACKEND_DIR.parent / ".env")

# Preservar valores originales del entorno para restauración controlada al salir del proceso
_orig_env = {
    "ENV": os.environ.get("ENV"),
    "TESTING": os.environ.get("TESTING"),
    "ARTIFACTS_DIR": os.environ.get("ARTIFACTS_DIR"),
    "SUPABASE_DB_URL": os.environ.get("SUPABASE_DB_URL"),
}

# Aislamiento estricto de artefactos y base de datos para pruebas
_real_artifacts_dir = BACKEND_DIR.parent / "artifacts"
_test_artifacts_temp = tempfile.TemporaryDirectory(prefix="test_artifacts_")
_test_artifacts_dir = Path(_test_artifacts_temp.name)

# Copiar fixtures mínimos necesarios para que la aplicación inicie con el modelo base
for fixture_name in [
    "model_v20261117002816.joblib",
    "metadata_v20261117002816.json",
    "active_version.json",
    "model_latest.joblib",
    "metadata_latest.json",
]:
    src_fixture = _real_artifacts_dir / fixture_name
    if src_fixture.exists():
        shutil.copyfile(src_fixture, _test_artifacts_dir / fixture_name)

os.environ["ENV"] = "testing"
os.environ["TESTING"] = "1"
os.environ["ARTIFACTS_DIR"] = str(_test_artifacts_dir)
_test_db_path = _test_artifacts_dir / "test_isolated.db"
os.environ["SUPABASE_DB_URL"] = f"sqlite:///{_test_db_path.as_posix()}"


def _cleanup_test_artifacts_on_exit():
    """Intenta eliminar el directorio temporal de pruebas y restaura el entorno al finalizar el proceso."""
    try:
        from app.database.connection import engine
        engine.dispose()
    except Exception:
        pass

    try:
        _test_artifacts_temp.cleanup()
    except Exception as exc:
        sys.stderr.write(
            f"[WARNING] No se pudo eliminar completamente el directorio temporal de pruebas '{_test_artifacts_dir}': {exc}\n"
        )
    finally:
        # Restaurar variables de entorno incondicionalmente al finalizar el proceso (Qodo Finding)
        for key, val in _orig_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


atexit.register(_cleanup_test_artifacts_on_exit)

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from app.config import settings
from app.main import app, lifespan
from app.services.ml_service import ml_service
from app.database.connection import SessionLocal
from app.database.models import ModelRun, Prediction, TrainingDataset


class TestRobustBackendAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 1. Asegurar aislamiento estricto y creación de tablas en SQLite
        if not settings.DATABASE_URL.startswith("sqlite"):
            raise RuntimeError(
                f"Seguridad de Pruebas: Se detectó una base de datos no aislada ({settings.DATABASE_URL}). "
                "Las pruebas requieren una base de datos SQLite aislada para no mutar entornos compartidos."
            )

        from app.database.connection import Base, engine
        Base.metadata.create_all(bind=engine)

        # 2. Inicializar registro del modelo activo si no existe (CI / entornos efímeros SQLite)
        with SessionLocal() as db:
            active_model = db.query(ModelRun).filter(ModelRun.model_version == ml_service.model_version).first()
            raw_m = ml_service.metadata.get("metrics", {})
            cm = raw_m.get("confusion_matrix", {})
            tn = cm.get("tn") if "tn" in cm else raw_m.get("true_negatives", 0)
            fp = cm.get("fp") if "fp" in cm else raw_m.get("false_positives", 0)
            fn = cm.get("fn") if "fn" in cm else raw_m.get("false_negatives", 0)
            tp = cm.get("tp") if "tp" in cm else raw_m.get("true_positives", 0)
            norm_m = {
                **raw_m,
                "confusion_matrix": {
                    "tn": int(tn),
                    "fp": int(fp),
                    "fn": int(fn),
                    "tp": int(tp),
                },
            }
            # Desactivar cualquier otro modelo activo para respetar la restricción única de un solo activo
            db.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})

            if not active_model:
                run_entry = ModelRun(
                    model_version=ml_service.model_version,
                    model_name=ml_service.metadata.get("model_name", "HistGradientBoostingClassifier"),
                    threshold=ml_service.threshold,
                    metrics=norm_m,
                    parameters=ml_service.metadata.get("parameters", {}),
                    is_active=True,
                )
                db.add(run_entry)
            else:
                active_model.metrics = norm_m
                active_model.is_active = True
            db.commit()

        cls.client = TestClient(app)
        # Iniciar sesión para obtener token de autenticación para rutas protegidas
        login_resp = cls.client.post(
            "/api/v1/auth/login",
            json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
        )
        if login_resp.status_code == 200:
            cls.token = login_resp.json()["access_token"]
            cls.auth_headers = {"Authorization": f"Bearer {cls.token}"}
        else:
            cls.token = ""
            cls.auth_headers = {}

    @classmethod
    def tearDownClass(cls):
        # 1. Gestionar ciclo de vida del cliente HTTP para no dejar conexiones pendientes (Qodo Code Review)
        if hasattr(cls, "client") and cls.client:
            try:
                cls.client.close()
            except Exception:
                pass
            cls.client = None

        # 2. Cerrar y disponer el pool de conexiones del engine de base de datos
        try:
            from app.database.connection import engine
            engine.dispose()
        except Exception:
            pass

        # NOTA DE ARQUITECTURA (Qodo Findings 1 y 2):
        # No restaurar las variables de aislamiento (ENV, TESTING, SUPABASE_DB_URL, ARTIFACTS_DIR)
        # en tearDownClass porque el engine en memoria permanece vinculado a la base de datos de pruebas.
        # Restaurarlas aquí provocaría que settings.DATABASE_URL se desincronice con el engine live,
        # disparando falsos errores de 'base de datos no aislada' en tests posteriores.
        # Las variables y la carpeta temporal se restauran limpiamente al finalizar el proceso en atexit.

    # =========================================================================
    # 1. PRUEBAS DE SALUD Y ARQUITECTURA
    # =========================================================================
    def test_01_healthcheck_and_headers(self):
        """Verifica el estado de salud, conexión a Supabase y cabeceras de tiempo."""
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "healthy")
        self.assertIn("active_model_version", data)
        self.assertAlmostEqual(data["threshold"], ml_service.threshold, places=2)
        # Verificar header de tiempo de procesamiento inyectado por middleware
        self.assertIn("x-process-time-ms", response.headers)
        # Verificar cabeceras de seguridad OWASP
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(response.headers.get("x-frame-options"), "DENY")
        self.assertEqual(response.headers.get("referrer-policy"), "strict-origin-when-cross-origin")

    # =========================================================================
    # 2. PRUEBAS DE SEGURIDAD Y AUTENTICACIÓN JWT
    # =========================================================================
    def test_02_auth_login_success(self):
        """Login exitoso parametrizado con credenciales de configuración."""
        response = self.client.post(
            "/api/v1/auth/login",
            json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("access_token", data)
        self.assertEqual(data["token_type"], "bearer")
        self.assertEqual(data["username"], settings.ADMIN_USERNAME)

    def test_03_auth_login_invalid_password(self):
        """Rechazo con 401 por credencial incorrecta con cabecera WWW-Authenticate (Qodo Finding 9)."""
        response = self.client.post(
            "/api/v1/auth/login",
            json={"username": settings.ADMIN_USERNAME, "password": "incorrect_test_credential_val"},
        )
        self.assertEqual(response.status_code, 401)
        data = response.json()
        self.assertIn("detail", data)
        self.assertIn("bearer", response.headers.get("www-authenticate", "").lower())

    def test_04_auth_login_invalid_username(self):
        """Rechazo con 401 por cuenta inexistente."""
        response = self.client.post(
            "/api/v1/auth/login",
            json={"username": "unregistered_test_account", "password": settings.ADMIN_PASSWORD},
        )
        self.assertEqual(response.status_code, 401)

    def test_04b_auth_login_non_ascii_credentials(self):
        """Verifica que credenciales con caracteres no ASCII ('ñ', tildes) devuelvan 401 sin fallar en 500 (Qodo Finding 15)."""
        response = self.client.post(
            "/api/v1/auth/login",
            json={"username": "usuario_con_ñ_y_tildes", "password": "contraseña_inválida_123"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertIn("bearer", response.headers.get("www-authenticate", "").lower())

    # =========================================================================
    # 3. PRUEBAS DE INFERENCIA EN TIEMPO REAL Y CASOS DE NEGOCIO
    # =========================================================================
    def test_05_predict_standard_insolvent_profile(self):
        """Inferencia para un perfil con ingresos típicos <=50K."""
        payload = {
            "age": 25,
            "workclass": "Private",
            "education_num": 9,
            "marital_status": "Never-married",
            "occupation": "Handlers-cleaners",
            "relationship": "Own-child",
            "race": "Black",
            "sex": "Male",
            "capital_gain": 0.0,
            "capital_loss": 0.0,
            "hours_per_week": 35,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["predicted_class"], "<=50K")
        self.assertLess(data["probability"], ml_service.threshold)
        self.assertAlmostEqual(data["threshold_applied"], ml_service.threshold, places=2)
        self.assertIn("No califica", data["recommendation"])
        self.assertGreater(data["latency_ms"], 0.0)

    def test_06_predict_high_solvency_profile(self):
        """Inferencia para un perfil solvente (alta probabilidad de >50K)."""
        payload = {
            "age": 52,
            "workclass": "Self-emp-inc",
            "education_num": 16,  # Doctorado
            "marital_status": "Married-civ-spouse",
            "occupation": "Exec-managerial",
            "relationship": "Husband",
            "race": "White",
            "sex": "Male",
            "capital_gain": 99999.0,  # Alta ganancia de capital
            "capital_loss": 0.0,
            "hours_per_week": 60,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["predicted_class"], ">50K")
        self.assertGreaterEqual(data["probability"], ml_service.threshold)
        self.assertIn("Califica para producto de crédito", data["recommendation"])

    def test_07_predict_unseen_category_robustness(self):
        """Resiliencia ante categorías no vistas en entrenamiento (handle_unknown='ignore')."""
        payload = {
            "age": 40,
            "workclass": "Cyber-Industry-99",  # Categoría inédita
            "education_num": 12,
            "marital_status": "Custom-Status",
            "occupation": "AI-Prompt-Engineer",  # Categoría inédita
            "relationship": "Unspecified",
            "race": "Other",
            "sex": "Female",
            "capital_gain": 1000.0,
            "capital_loss": 0.0,
            "hours_per_week": 40,
            "native_country": "Moon-Colony",  # País inédito
        }
        response = self.client.post("/api/v1/predict", json=payload)
        # No debe colapsar con 500, debe manejar la categoría desconocida e inferir
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn(data["predicted_class"], [">50K", "<=50K"])

    # =========================================================================
    # 4. PRUEBAS DE FRONTERA Y VALIDACIÓN ESTRICTA (422 UNPROCESSABLE ENTITY)
    # =========================================================================
    def test_08_predict_validation_underage(self):
        """Rechazo si el solicitante es menor a 17 años."""
        payload = {
            "age": 16,  # Límite inferior violado
            "workclass": "Private",
            "education_num": 10,
            "marital_status": "Never-married",
            "occupation": "Other-service",
            "relationship": "Own-child",
            "race": "White",
            "sex": "Male",
            "capital_gain": 0.0,
            "capital_loss": 0.0,
            "hours_per_week": 20,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 422)

    def test_09_predict_validation_overage(self):
        """Rechazo si la edad supera los 100 años."""
        payload = {
            "age": 105,  # Límite superior violado
            "workclass": "Private",
            "education_num": 10,
            "marital_status": "Never-married",
            "occupation": "Other-service",
            "relationship": "Own-child",
            "race": "White",
            "sex": "Male",
            "capital_gain": 0.0,
            "capital_loss": 0.0,
            "hours_per_week": 20,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 422)

    def test_10_predict_validation_negative_capital(self):
        """Rechazo si la ganancia de capital es negativa."""
        payload = {
            "age": 35,
            "workclass": "Private",
            "education_num": 10,
            "marital_status": "Never-married",
            "occupation": "Sales",
            "relationship": "Not-in-family",
            "race": "White",
            "sex": "Female",
            "capital_gain": -150.0,  # Inválido
            "capital_loss": 0.0,
            "hours_per_week": 40,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 422)

    def test_11_predict_validation_empty_whitespace_string(self):
        """Rechazo si un atributo de texto contiene únicamente espacios en blanco."""
        payload = {
            "age": 35,
            "workclass": "   ",  # Vacío tras sanitizar
            "education_num": 10,
            "marital_status": "Never-married",
            "occupation": "Sales",
            "relationship": "Not-in-family",
            "race": "White",
            "sex": "Female",
            "capital_gain": 0.0,
            "capital_loss": 0.0,
            "hours_per_week": 40,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 422)

    def test_12_predict_validation_missing_field(self):
        """Rechazo cuando falta una propiedad requerida del contrato."""
        payload = {
            "age": 35,
            # Falta workclass
            "education_num": 10,
            "marital_status": "Never-married",
            "occupation": "Sales",
            "relationship": "Not-in-family",
            "race": "White",
            "sex": "Female",
            "capital_gain": 0.0,
            "capital_loss": 0.0,
            "hours_per_week": 40,
            "native_country": "United-States",
        }
        response = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(response.status_code, 422)

    # =========================================================================
    # 5. PRUEBAS DE MÉTRICAS Y CONTRATO CRISP-ML(Q)
    # =========================================================================
    def test_13_metrics_contract_and_thresholds(self):
        """Verifica que las métricas expuestas satisfagan todas las metas de negocio."""
        response = self.client.get("/api/v1/metrics")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertAlmostEqual(data["threshold"], ml_service.threshold, places=2)
        metrics = data["metrics"]
        self.assertGreaterEqual(metrics["mcc"], 0.55, "MCC debe ser >= 0.55")
        self.assertGreaterEqual(metrics["precision"], 0.75, "Precision debe ser >= 0.75")
        self.assertGreaterEqual(metrics["recall"], 0.60, "Recall debe ser >= 0.60")
        self.assertGreaterEqual(metrics["roc_auc"], 0.90, "ROC-AUC debe ser >= 0.90")
        
        cm = metrics["confusion_matrix"]
        self.assertTrue(all(k in cm for k in ["tn", "fp", "fn", "tp"]))
        self.assertGreater(cm["tp"], 0)
        self.assertGreater(cm["tn"], 0)

    # =========================================================================
    # 6. PRUEBAS DE HISTORIAL Y PROTECCIÓN DE DATOS (FINDING 3)
    # =========================================================================
    def test_14_history_unauthenticated_rejected(self):
        """Rechazo con 401 en /history para peticiones anónimas sin token Bearer."""
        response = self.client.get("/api/v1/history")
        self.assertEqual(response.status_code, 401)

    def test_14b_history_authenticated_pagination(self):
        """Verifica la consulta con paginación y token de autenticación en Supabase."""
        response = self.client.get("/api/v1/history?limit=3&offset=0", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertLessEqual(len(data), 3)
        if len(data) >= 2:
            self.assertGreaterEqual(data[0]["id"], data[1]["id"])

    # =========================================================================
    # 7. PRUEBAS DE CARGA DE DATASET, SEGURIDAD Y VALIDACIÓN (FINDINGS 2, 3, 7, 11)
    # =========================================================================
    def test_15_upload_dataset_unauthenticated_rejected(self):
        """Rechazo con 401 en /train/upload si no se proporciona autenticación."""
        fake_file = io.BytesIO(b"age,income\n30,<=50K")
        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("dataset.csv", fake_file, "text/csv")},
        )
        self.assertEqual(response.status_code, 401)

    def test_15b_upload_dataset_reject_non_csv(self):
        """Rechazo con 400 si el archivo subido no es CSV."""
        fake_file = io.BytesIO(b"some binary or text content")
        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("dataset.txt", fake_file, "text/plain")},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Solo se admiten archivos con extensión .csv", response.json()["detail"])

    def test_16_upload_dataset_reject_empty_csv(self):
        """Rechazo con 400 si el archivo CSV está vacío (0 bytes)."""
        empty_file = io.BytesIO(b"")
        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("empty.csv", empty_file, "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 400)

    def test_17_upload_dataset_reject_missing_columns(self):
        """Rechazo con 400 si el CSV no contiene las columnas censales obligatorias."""
        bad_csv = io.BytesIO(b"name,surname,phone\n" + b"Juan,Perez,71234567\n" * 12)
        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("invalido.csv", bad_csv, "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("carece de las siguientes columnas requeridas", response.json()["detail"])

    def test_17b_upload_dataset_row_by_row_dedup_and_invalids(self):
        """Valida carga fila por fila: rechaza inválidas y duplicadas sin abortar el lote y reporta conteos exactos."""
        csv_header = "age,workclass,education_num,marital_status,occupation,relationship,race,sex,capital_gain,capital_loss,hours_per_week,native_country,income\n"
        valid_rows = [
            f"{25 + i},Private,10,Never-married,Sales,Not-in-family,White,Male,0,0,40,United-States,<=50K\n"
            for i in range(6)
        ] + [
            f"{42 + i},Self-emp-inc,14,Married-civ-spouse,Exec-managerial,Husband,White,Male,{3000 + i * 100},0,50,United-States,>50K\n"
            for i in range(6)
        ]
        # 2 duplicadas dentro del mismo archivo + 3 inválidas (etiqueta espuria, edad fuera de rango, vacío)
        dup_rows = [valid_rows[0], valid_rows[6]]
        invalid_rows = [
            "35,Private,10,Never-married,Sales,Not-in-family,White,Male,0,0,40,United-States,INVALID_LABEL\n",
            "150,Private,10,Never-married,Sales,Not-in-family,White,Male,0,0,40,United-States,<=50K\n",
            "30,,10,Never-married,Sales,Not-in-family,White,Male,0,0,40,United-States,<=50K\n",
        ]
        csv_content = (csv_header + "".join(valid_rows + dup_rows + invalid_rows)).encode("utf-8")
        file_obj = io.BytesIO(csv_content)

        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("mixed_batch.csv", file_obj, "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["total_rows"], 17)
        self.assertEqual(data["inserted_rows"], 12)
        self.assertEqual(data["rows_ingested"], 12)
        self.assertEqual(data["duplicate_rows"], 2)
        self.assertEqual(data["invalid_rows"], 3)
        self.assertGreaterEqual(len(data["sample_errors"]), 3)
        self.assertIn("Se enviaron 17 filas para carga", data["message"])

        # Re-subir el mismo archivo debe detectar las 12 válidas como duplicadas contra la BD
        response_second = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("mixed_batch_retry.csv", io.BytesIO(csv_content), "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(response_second.status_code, 200)
        data2 = response_second.json()
        self.assertEqual(data2["inserted_rows"], 0)
        self.assertEqual(data2["duplicate_rows"], 14)
        self.assertEqual(data2["invalid_rows"], 3)

    def test_17c_upload_dataset_200_rows_teacher_scenario(self):
        """Escenario exacto de evaluación: 200 filas = 120 válidas nuevas + 30 duplicadas + 50 inválidas."""
        csv_header = "age,workclass,education_num,marital_status,occupation,relationship,race,sex,capital_gain,capital_loss,hours_per_week,native_country,income\n"
        new_valid = [
            f"{20 + (i % 60)},Private,{8 + (i % 8)},Never-married,Sales,Not-in-family,White,Male,{100 + i},0,{30 + (i % 30)},United-States,{'<=50K' if i < 60 else '>50K'}\n"
            for i in range(120)
        ]
        dups = new_valid[:30]
        invalids = [
            f"{200 + i},Private,10,Never-married,Sales,Not-in-family,White,Male,0,0,40,United-States,<=50K\n"
            for i in range(50)
        ]
        csv_content = (csv_header + "".join(new_valid + dups + invalids)).encode("utf-8")

        resp = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("evaluacion_200.csv", io.BytesIO(csv_content), "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total_rows"], 200)
        self.assertEqual(data["inserted_rows"], 120)
        self.assertEqual(data["duplicate_rows"], 30)
        self.assertEqual(data["invalid_rows"], 50)
        self.assertEqual(
            data["message"],
            "Se enviaron 200 filas para carga: Se cargaron exitosamente 120 filas, 30 filas no fueron cargadas por duplicidad, 50 filas eran inválidas.",
        )

    def test_18_upload_dataset_dotted_headers_and_uppercase_extension(self):
        """Carga exitosa soportando cabeceras con puntos de Kaggle y extensión .CSV en mayúsculas."""
        csv_header = "age,workclass,education.num,marital.status,occupation,relationship,race,sex,capital.gain,capital.loss,hours.per.week,native.country,income\n"
        rows = [
            f"{28 + i},Private,9,Never-married,Handlers-cleaners,Not-in-family,Black,Male,{50 + i},0,40,United-States,<=50K\n"
            for i in range(6)
        ] + [
            f"{50 + i},Self-emp-inc,14,Married-civ-spouse,Prof-specialty,Husband,White,Male,{10000 + i * 10},0,45,United-States,>50K\n"
            for i in range(6)
        ]
        csv_content = (csv_header + "".join(rows)).encode("utf-8")

        response = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("BATCH_KAGGLE_DOTTED.CSV", io.BytesIO(csv_content), "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["inserted_rows"], 12)
        self.assertEqual(data["duplicate_rows"], 0)
        self.assertEqual(data["invalid_rows"], 0)

    def test_18b_human_validation_and_training_stats(self):
        """Verifica que /predict guarde actual_class=NULL, que PATCH /history/{id}/actual lo actualice y que /train/stats excluya no validadas."""
        payload = {
            "age": 48,
            "workclass": "Private",
            "education_num": 15,
            "marital_status": "Married-civ-spouse",
            "occupation": "Exec-managerial",
            "relationship": "Husband",
            "race": "White",
            "sex": "Male",
            "capital_gain": 12345.0,
            "capital_loss": 0.0,
            "hours_per_week": 50,
            "native_country": "United-States",
        }
        pred_resp = self.client.post("/api/v1/predict", json=payload)
        self.assertEqual(pred_resp.status_code, 200)
        pred_id = pred_resp.json()["prediction_id"]
        self.assertIsNotNone(pred_id)

        # Verificar estadísticas antes de validar
        stats_before = self.client.get("/api/v1/train/stats", headers=self.auth_headers).json()
        self.assertGreaterEqual(stats_before["pending_validation_predictions"], 1)

        # Validar manualmente con monto numérico en USD (ej. $32,500 -> <=50K y luego $68,500 -> >50K)
        patch_usd_low = self.client.patch(
            f"/api/v1/history/{pred_id}/actual",
            json={"actual_income_usd": 32500.0},
            headers=self.auth_headers,
        )
        self.assertEqual(patch_usd_low.status_code, 200)
        self.assertEqual(patch_usd_low.json()["actual_class"], "<=50K")
        self.assertEqual(patch_usd_low.json()["actual_income_usd"], 32500.0)

        # Validar manualmente el resultado REAL con monto >50000 USD -> deriva automáticamente >50K
        patch_resp = self.client.patch(
            f"/api/v1/history/{pred_id}/actual",
            json={"actual_income_usd": 68500.0},
            headers=self.auth_headers,
        )
        self.assertEqual(patch_resp.status_code, 200)
        patched = patch_resp.json()
        self.assertEqual(patched["id"], pred_id)
        self.assertEqual(patched["predicted_class"], ">50K")
        self.assertEqual(patched["actual_class"], ">50K")
        self.assertEqual(patched["actual_income_usd"], 68500.0)
        self.assertEqual(patched["source"], "prediction")

        # Estadísticas tras validar: human_validated sube en 1 y pending baja en 1
        stats_after = self.client.get("/api/v1/train/stats", headers=self.auth_headers).json()
        self.assertEqual(stats_after["human_validated_predictions"], stats_before["human_validated_predictions"] + 1)
        self.assertEqual(stats_after["pending_validation_predictions"], stats_before["pending_validation_predictions"] - 1)
        self.assertEqual(stats_after["trainable_records"], stats_before["trainable_records"] + 1)

        # Verificar que un CSV con esa misma fila ya validada a mano se detecte como duplicada
        csv_dup_human = (
            "age,workclass,education_num,marital_status,occupation,relationship,race,sex,capital_gain,capital_loss,hours_per_week,native_country,income\n"
            "48,Private,15,Married-civ-spouse,Exec-managerial,Husband,White,Male,12345,0,50,United-States,>50K\n"
        ).encode("utf-8")
        dup_resp = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("dup_human.csv", io.BytesIO(csv_dup_human), "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertEqual(dup_resp.json()["inserted_rows"], 0)
        self.assertEqual(dup_resp.json()["duplicate_rows"], 1)

    def test_18d_upload_excel_semicolon_bom_and_malformed_rows(self):
        """Tolera CSV guardado en Excel español (separador ';', UTF-8 BOM) y filas con columnas extra sin abortar."""
        excel_csv = (
            "\ufeffage;workclass;education_num;marital_status;occupation;relationship;race;sex;capital_gain;capital_loss;hours_per_week;native_country;income\n"
            "41;Private;13;Married-civ-spouse;Exec-managerial;Husband;White;Male;4321;0;45;United-States;>50K\n"
            "27;Private;9;Never-married;Sales;Not-in-family;White;Female;0;0;38;United-States;<=50K\n"
            "41;Private;13;Married-civ-spouse;Exec-managerial;Husband;White;Male;4321;0;45;United-States;>50K\n"
            "35;Private;10;Never-married;Sales;Not-in-family;White;Male;0;0;40;United-States;<=50K;COLUMNA_EXTRA\n"
            "35;Private;10;FILA_INCOMPLETA\n"
        ).encode("utf-8")

        resp = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("excel_bolivia.csv", io.BytesIO(excel_csv), "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["total_rows"], 5)
        self.assertEqual(data["inserted_rows"], 2)
        self.assertEqual(data["duplicate_rows"], 1)
        self.assertEqual(data["invalid_rows"], 2)
        self.assertTrue(any("número de columnas incorrecto" in e for e in data["sample_errors"]))

    def test_18c_retrain_unauthenticated_rejected(self):
        """Rechazo con 401 en /retrain si no se suministra token Bearer (Finding 3)."""
        response = self.client.post("/api/v1/retrain")
        self.assertEqual(response.status_code, 401)

    # =========================================================================
    # 8. PRUEBAS DE COMUNICACIÓN EN TIEMPO REAL (WEBSOCKET) (FINDINGS 1, 8, 12)
    # =========================================================================
    def test_19_websocket_retrain_stream(self):
        """Verifica el handshake WebSocket autenticado con query token, recepción de bienvenida y respuesta a ping (Qodo Finding 11)."""
        with self.client.websocket_connect(f"/ws/retrain?token={self.token}") as websocket:
            welcome_msg = websocket.receive_json()
            self.assertEqual(welcome_msg["stage"], "connected")
            self.assertIn("Conectado", welcome_msg["message"])

            # Probar ping - pong
            websocket.send_text("ping")
            pong_msg = websocket.receive_text()
            self.assertEqual(pong_msg, "pong")

    def test_19b_websocket_invalid_token_rejected(self):
        """Rechazo del handshake con código de política violada ante token inválido (Finding 1)."""
        with self.assertRaises(Exception):
            with self.client.websocket_connect("/ws/retrain?token=invalid_forged_token"):
                pass

    def test_19c_websocket_in_band_authentication(self):
        """Verifica que la autenticación en banda sobre WebSocket funcione sin token en query URL (Qodo Finding 11)."""
        with self.client.websocket_connect("/ws/retrain") as websocket:
            # Enviar mensaje de autenticación en banda antes del timeout
            websocket.send_text(json.dumps({"type": "auth", "token": self.token}))
            resp = websocket.receive_json()
            self.assertEqual(resp.get("stage"), "auth")
            self.assertEqual(resp.get("status"), "authenticated")
            welcome = websocket.receive_json()
            self.assertEqual(welcome.get("stage"), "connected")

    # =========================================================================
    # 9. PRUEBAS DE RESILIENCIA EN ARRANQUE Y RECUPERACIÓN DE MLOPS (QODO BUGS)
    # =========================================================================
    def test_20_predict_recovery_in_fallback_preserves_active_run(self):
        """Verifica que la auto-recuperación de ModelRun en fallback no reactive modelos obsoletos (Qodo Issue 1)."""
        original_fallback = ml_service.is_fallback
        original_version = ml_service.model_version
        test_fallback_version = "v_test_fallback_recovery_999"
        test_active_version = "v_test_active_retrained_999"

        with SessionLocal() as db:
            # Limpiar previos si existieran respetando restricciones de integridad referencial
            db.query(Prediction).filter(Prediction.model_version.in_([test_fallback_version, test_active_version])).delete()
            db.query(ModelRun).filter(ModelRun.model_version.in_([test_fallback_version, test_active_version])).delete()
            # Desactivar temporalmente el modelo activo real para respetar el índice de unicidad parcial
            db.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})
            # Crear un run activo existente en DB
            active_run = ModelRun(
                model_version=test_active_version,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.65, "confusion_matrix": {"tn": 10, "fp": 1, "fn": 1, "tp": 10}},
                is_active=True,
            )
            db.add(active_run)
            db.commit()

        try:
            # Simular que el servicio está en modo degradado (fallback)
            ml_service.is_fallback = True
            ml_service.model_version = test_fallback_version

            # Ejecutar una predicción que disparará la auto-recuperación de ModelRun en DB
            payload = {
                "age": 35,
                "workclass": "Private",
                "education_num": 13,
                "marital_status": "Married-civ-spouse",
                "occupation": "Exec-managerial",
                "relationship": "Husband",
                "race": "White",
                "sex": "Male",
                "capital_gain": 0.0,
                "capital_loss": 0.0,
                "hours_per_week": 40,
                "native_country": "United-States",
            }
            resp = self.client.post("/api/v1/predict", json=payload)
            self.assertEqual(resp.status_code, 200)

            # Verificar en DB que la versión de fallback se insertó como is_active=False
            with SessionLocal() as db:
                rec_run = db.query(ModelRun).filter(ModelRun.model_version == test_fallback_version).first()
                self.assertIsNotNone(rec_run)
                self.assertFalse(rec_run.is_active, "El run de respaldo insertado por predict no debe marcarse como activo")

                active_check = db.query(ModelRun).filter(ModelRun.model_version == test_active_version).first()
                self.assertIsNotNone(active_check)
                self.assertTrue(active_check.is_active, "El run retrenado activo debe permanecer como activo")
        finally:
            ml_service.is_fallback = original_fallback
            ml_service.model_version = original_version
            with SessionLocal() as db:
                db.query(Prediction).filter(Prediction.model_version.in_([test_fallback_version, test_active_version])).delete()
                db.query(ModelRun).filter(ModelRun.model_version.in_([test_fallback_version, test_active_version])).delete()
                current_real = db.query(ModelRun).order_by(ModelRun.id.desc()).first()
                if current_real:
                    current_real.is_active = True
                db.commit()

    def test_21_startup_reconciliation_handles_concurrent_version_change(self):
        """Verifica que el arranque maneje cambios concurrentes de versión activa en DB (Qodo Issue 2)."""
        test_new_active_version = "v_test_concurrent_active_888"

        with SessionLocal() as db:
            db.query(ModelRun).filter(ModelRun.model_version == test_new_active_version).delete()
            db.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})
            new_run = ModelRun(
                model_version=test_new_active_version,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.62, "confusion_matrix": {"tn": 10, "fp": 1, "fn": 1, "tp": 10}},
                is_active=True,
            )
            db.add(new_run)
            db.commit()

        try:
            # Simular la secuencia de startup de lifespan:
            # 1. Probe inicial ve None o versión previa
            active_db_version = "v_previa_inexistente"
            ml_service.load_active_model(target_version=active_db_version, raise_on_missing=False)

            # 2. La segunda consulta en DB descubre que ahora la activa es test_new_active_version
            with SessionLocal() as db:
                current_active = db.query(ModelRun).filter(ModelRun.is_active == True).order_by(ModelRun.id.desc()).first()
                current_active_version = current_active.model_version if current_active else None

                self.assertNotEqual(current_active_version, active_db_version)

                # El arranque detecta el cambio e intenta recargar la versión actual
                active_db_version = current_active_version
                ml_service.load_active_model(target_version=active_db_version, raise_on_missing=False)

                # Como test_new_active_version no tiene archivo en disco, entra en modo fallback
                self.assertTrue(ml_service.is_fallback)

                # Y verifica que la versión activa en DB NO haya sido desactivada
                active_check = db.query(ModelRun).filter(ModelRun.model_version == test_new_active_version).first()
                self.assertTrue(active_check.is_active)
        finally:
            with SessionLocal() as db:
                db.query(ModelRun).filter(ModelRun.model_version == test_new_active_version).delete()
                # Restaurar el modelo actual como activo
                current_real = db.query(ModelRun).order_by(ModelRun.id.desc()).first()
                if current_real:
                    current_real.is_active = True
                db.commit()
            ml_service.load_active_model(raise_on_missing=False)

    def test_22_concurrent_active_unique_constraint_enforced(self):
        """Verifica que el índice único parcial impida tener más de un modelo activo en base de datos."""
        v_test_a = "v_test_unique_active_a"
        v_test_b = "v_test_unique_active_b"

        with SessionLocal() as db:
            db.query(ModelRun).filter(ModelRun.model_version.in_([v_test_a, v_test_b])).delete()
            # Desactivar temporalmente cualquier activo
            db.query(ModelRun).filter(ModelRun.is_active == True).update({"is_active": False})
            run_a = ModelRun(
                model_version=v_test_a,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.60, "confusion_matrix": {"tn": 1, "fp": 0, "fn": 0, "tp": 1}},
                is_active=True,
            )
            db.add(run_a)
            db.commit()

            # Intentar insertar un segundo modelo con is_active=True debe disparar IntegrityError
            run_b = ModelRun(
                model_version=v_test_b,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.60, "confusion_matrix": {"tn": 1, "fp": 0, "fn": 0, "tp": 1}},
                is_active=True,
            )
            db.add(run_b)
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            # Pero insertarlo como inactivo sí está permitido
            run_b_inactive = ModelRun(
                model_version=v_test_b,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.60, "confusion_matrix": {"tn": 1, "fp": 0, "fn": 0, "tp": 1}},
                is_active=False,
            )
            db.add(run_b_inactive)
            db.commit()

            # Limpiar
            db.query(ModelRun).filter(ModelRun.model_version.in_([v_test_a, v_test_b])).delete()
            # Restaurar el modelo real más reciente como activo
            current_real = db.query(ModelRun).order_by(ModelRun.id.desc()).first()
            if current_real:
                current_real.is_active = True
            db.commit()

    def _seed_clean_trainable_rows_in_db(self, n_per_class: int = 120):
        """Inserta registros sintéticos separables con actual_class en la BD SQLite aislada para pruebas de reentrenamiento."""
        from app.services.dataset_ingestion_service import compute_record_hash

        with SessionLocal() as db:
            existing_count = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()
            if existing_count >= n_per_class * 2:
                return
            rows = []
            for i in range(n_per_class):
                inp_low = {
                    "age": 18 + (i % 15),
                    "workclass": "Private",
                    "education_num": 7 + (i % 3),
                    "marital_status": "Never-married",
                    "occupation": "Handlers-cleaners",
                    "relationship": "Own-child",
                    "race": "White",
                    "sex": "Female",
                    "capital_gain": float(i % 50),
                    "capital_loss": 0.0,
                    "hours_per_week": 20 + (i % 15),
                    "native_country": "United-States",
                }
                rows.append(
                    {
                        "model_version": None,
                        "input_data": inp_low,
                        "predicted_class": None,
                        "actual_class": "<=50K",
                        "probability": None,
                        "latency_ms": None,
                        "source": "csv_upload",
                        "row_hash": compute_record_hash(inp_low, "<=50K"),
                    }
                )
                inp_high = {
                    "age": 42 + (i % 20),
                    "workclass": "Self-emp-inc",
                    "education_num": 14 + (i % 3),
                    "marital_status": "Married-civ-spouse",
                    "occupation": "Exec-managerial",
                    "relationship": "Husband",
                    "race": "White",
                    "sex": "Male",
                    "capital_gain": float(10000 + i * 25),
                    "capital_loss": 0.0,
                    "hours_per_week": 45 + (i % 20),
                    "native_country": "United-States",
                }
                rows.append(
                    {
                        "model_version": None,
                        "input_data": inp_high,
                        "predicted_class": None,
                        "actual_class": ">50K",
                        "probability": None,
                        "latency_ms": None,
                        "source": "csv_upload",
                        "row_hash": compute_record_hash(inp_high, ">50K"),
                    }
                )
            # Evitar colisión con hashes previos
            existing_h = {h for (h,) in db.query(Prediction.row_hash).filter(Prediction.row_hash.isnot(None)).all()}
            to_insert = [r for r in rows if r["row_hash"] not in existing_h]
            if to_insert:
                db.bulk_insert_mappings(Prediction, to_insert)
                db.commit()

    def test_23_failed_retrain_does_not_leave_uncommitted_model_active(self):
        """Verifica que un fallo durante el commit de reentrenamiento no deje activo un modelo no confirmado (Qodo Finding 1)."""
        from unittest.mock import patch
        from sqlalchemy.orm import Session
        from app.services.retrain_service import run_retrain_pipeline

        self._seed_clean_trainable_rows_in_db(120)

        active_version_file = settings.ARTIFACTS_DIR / "active_version.json"
        with open(active_version_file, "r", encoding="utf-8") as f:
            manifest_before = json.load(f)
        version_before = manifest_before["model_version"]

        def crash_commit(*args, **kwargs):
            raise RuntimeError("Fallo simulado de base de datos durante commit de reentrenamiento")

        with patch.object(Session, "commit", side_effect=crash_commit):
            with self.assertRaises(RuntimeError):
                run_retrain_pipeline()

        with open(active_version_file, "r", encoding="utf-8") as f:
            manifest_after = json.load(f)

        self.assertEqual(manifest_after["model_version"], version_before)
        self.assertEqual(ml_service.model_version, version_before)

    def test_24_retrain_uses_only_validated_rows_and_not_ai_unvalidated(self):
        """Verifica que el reentrenamiento lea solo filas con actual_class IS NOT NULL y un rechazado no lo bloquee."""
        self._seed_clean_trainable_rows_in_db(120)

        with SessionLocal() as db:
            # Contar filas entrenables vs filas IA pendientes
            trainable_count = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()
            pending_ai_count = db.query(Prediction).filter(Prediction.actual_class.is_(None)).count()
            self.assertGreater(pending_ai_count, 0, "Debe existir al menos una predicción IA sin validar para verificar exclusión")

        v_rejected = "v_test_rejected_candidate_888"
        with SessionLocal() as db:
            db.query(ModelRun).filter(ModelRun.model_version == v_rejected).delete()
            rejected_run = ModelRun(
                model_version=v_rejected,
                model_name="HistGradientBoostingClassifier",
                threshold=0.77,
                metrics={"mcc": 0.40, "confusion_matrix": {"tn": 1, "fp": 0, "fn": 0, "tp": 1}},
                is_active=False,
            )
            db.add(rejected_run)
            db.commit()

        try:
            from app.services.retrain_service import run_retrain_pipeline
            result = run_retrain_pipeline()
            self.assertEqual(result.get("status"), "success")
            self.assertEqual(result.get("training_rows_used"), trainable_count)
            self.assertNotEqual(result.get("new_model_version"), v_rejected)
        finally:
            with SessionLocal() as db:
                db.query(ModelRun).filter(ModelRun.model_version == v_rejected).delete()
                real_active = db.query(ModelRun).filter(ModelRun.is_active == True).first()
                if not real_active:
                    last_run = db.query(ModelRun).order_by(ModelRun.id.desc()).first()
                    if last_run:
                        last_run.is_active = True
                    db.commit()

    def test_25_failed_publication_restores_dataset_status(self):
        """Verifica que la compensación ante fallo de publicación restaure el estado del dataset (Qodo Finding 2)."""
        from unittest.mock import patch
        import shutil

        self._seed_clean_trainable_rows_in_db(120)

        with SessionLocal() as db:
            ds = TrainingDataset(
                filename="test_dataset_retry.csv",
                row_count=100,
                total_rows=100,
                inserted_rows=100,
                duplicate_rows=0,
                invalid_rows=0,
                file_size_bytes=1024,
                status="uploaded",
                notes="db_only_test",
            )
            db.add(ds)
            db.commit()
            db.refresh(ds)
            ds_id = ds.id

        def crash_copyfile(*args, **kwargs):
            raise OSError("Fallo simulado de disco durante copia de artefactos de compatibilidad")

        try:
            from app.services.retrain_service import run_retrain_pipeline
            with patch.object(shutil, "copyfile", side_effect=crash_copyfile):
                with self.assertRaises(RuntimeError):
                    run_retrain_pipeline(dataset_id=ds_id)

            with SessionLocal() as db:
                ds_check = db.query(TrainingDataset).filter(TrainingDataset.id == ds_id).first()
                self.assertIsNotNone(ds_check)
                self.assertEqual(ds_check.status, "uploaded")
        finally:
            with SessionLocal() as db:
                db.query(TrainingDataset).filter(TrainingDataset.id == ds_id).delete()
                db.commit()

    def test_26_list_and_switch_model_versions_in_realtime(self):
        """Verifica que GET /models liste versiones y POST /models/{v}/activate alterne el modelo y sus métricas en vivo."""
        models_resp = self.client.get("/api/v1/models")
        self.assertEqual(models_resp.status_code, 200)
        models = models_resp.json()
        activatable = [m for m in models if m["can_activate"]]
        self.assertGreaterEqual(len(activatable), 2, "Debe haber al menos 2 versiones activables tras el reentrenamiento")

        current_serving = next(m for m in activatable if m["is_serving"])
        other_model = next(m for m in activatable if not m["is_serving"])

        # Sin autenticación debe devolver 401
        unauth = self.client.post(f"/api/v1/models/{other_model['model_version']}/activate")
        self.assertEqual(unauth.status_code, 401)

        # Alternar al otro modelo en vivo
        act_resp = self.client.post(
            f"/api/v1/models/{other_model['model_version']}/activate",
            headers=self.auth_headers,
        )
        self.assertEqual(act_resp.status_code, 200)
        act_data = act_resp.json()
        self.assertEqual(act_data["active_model_version"], other_model["model_version"])
        self.assertEqual(act_data["previous_model_version"], current_serving["model_version"])

        # Verificar que GET /metrics refleja inmediatamente la versión y métricas del modelo recién activado
        metrics_after = self.client.get("/api/v1/metrics").json()
        self.assertEqual(metrics_after["model_version"], other_model["model_version"])
        self.assertAlmostEqual(metrics_after["threshold"], other_model["threshold"], places=3)
        self.assertAlmostEqual(metrics_after["metrics"]["mcc"], other_model["metrics"]["mcc"], places=3)

        # Volver a alternar a la versión anterior y confirmar que las métricas cambian nuevamente
        act_back = self.client.post(
            f"/api/v1/models/{current_serving['model_version']}/activate",
            headers=self.auth_headers,
        )
        self.assertEqual(act_back.status_code, 200)
        metrics_back = self.client.get("/api/v1/metrics").json()
        self.assertEqual(metrics_back["model_version"], current_serving["model_version"])

    def test_27_multi_worker_sync_reloads_when_manifest_changes(self):
        """Qodo Finding #1: Verifica que un worker sincronice automáticamente su snapshot cuando otro worker actualiza active_version.json."""
        models = [m for m in self.client.get("/api/v1/models").json() if m["can_activate"]]
        self.assertGreaterEqual(len(models), 2)
        current = next(m for m in models if m["is_serving"])
        other = next(m for m in models if not m["is_serving"])

        # Simular que OTRO worker actualizó active_version.json en disco sin recargar nuestro ml_service local
        manifest_path = settings.ARTIFACTS_DIR / "active_version.json"
        orig_bytes = manifest_path.read_bytes()
        try:
            new_manifest = {
                "model_version": other["model_version"],
                "model_file": f"model_{other['model_version']}.joblib",
                "metadata_file": f"metadata_{other['model_version']}.json",
                "threshold": other["threshold"],
                "published_at": "2026-12-04T23:59:59+00:00",
            }
            manifest_path.write_text(json.dumps(new_manifest), encoding="utf-8")
            # Forzar mtime distinto para independencia de resolución del filesystem
            st = os.stat(manifest_path)
            os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

            # Al consultar /metrics o /predict, este worker debe sincronizar automáticamente a `other`
            m_after = self.client.get("/api/v1/metrics").json()
            self.assertEqual(m_after["model_version"], other["model_version"])
            self.assertEqual(ml_service.model_version, other["model_version"])
        finally:
            manifest_path.write_bytes(orig_bytes)
            st = os.stat(manifest_path)
            os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
            ml_service.load_active_model(target_version=current["model_version"], raise_on_missing=False)

    def test_28_sqlite_legacy_schema_upgrade_preserves_data(self):
        """Qodo Finding #2: Verifica migración idempotente de una BD SQLite heredada preservando filas existentes."""
        from sqlalchemy import create_engine
        from app.database.sqlite_migrations import upgrade_sqlite_schema

        legacy_db_path = Path(settings.ARTIFACTS_DIR) / "legacy_upgrade_test.db"
        legacy_engine = create_engine(
            f"sqlite:///{legacy_db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        try:
            with legacy_engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE model_runs (
                        id INTEGER PRIMARY KEY,
                        model_version VARCHAR(40) NOT NULL UNIQUE,
                        model_name VARCHAR(100) NOT NULL,
                        trained_at DATETIME NOT NULL,
                        threshold FLOAT NOT NULL,
                        metrics JSON NOT NULL,
                        parameters JSON NOT NULL,
                        is_active BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE predictions (
                        id INTEGER PRIMARY KEY,
                        created_at DATETIME NOT NULL,
                        model_version VARCHAR(40) NOT NULL,
                        input_data JSON NOT NULL,
                        predicted_class VARCHAR(10) NOT NULL,
                        probability FLOAT NOT NULL,
                        latency_ms FLOAT NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE training_datasets (
                        id INTEGER PRIMARY KEY,
                        filename VARCHAR(255) NOT NULL,
                        uploaded_at DATETIME NOT NULL,
                        row_count INTEGER NOT NULL CHECK (row_count > 0),
                        file_size_bytes BIGINT,
                        status VARCHAR(50) NOT NULL,
                        notes TEXT
                    )
                """))
                conn.execute(text("""
                    INSERT INTO predictions (id, created_at, model_version, input_data, predicted_class, probability, latency_ms)
                    VALUES (1, '2026-11-17 00:00:00', 'v20261117002816', '{"age": 40}', '>50K', 0.91, 10.5)
                """))
                conn.execute(text("""
                    INSERT INTO training_datasets (id, filename, uploaded_at, row_count, file_size_bytes, status, notes)
                    VALUES (1, 'old.csv', '2026-11-17 00:00:00', 50, 2048, 'processed', 'legacy')
                """))

            # Ejecutar migración dos veces para probar idempotencia
            upgrade_sqlite_schema(legacy_engine)
            upgrade_sqlite_schema(legacy_engine)

            with legacy_engine.begin() as conn:
                # 1. Datos heredados preservados con source='prediction' y actual_class=NULL
                row = conn.execute(
                    text("SELECT id, predicted_class, actual_class, actual_income_usd, source FROM predictions WHERE id = 1")
                ).fetchone()
                self.assertEqual(tuple(row), (1, ">50K", None, None, "prediction"))

                # 2. Ahora permite insertar filas CSV con predicted_class=NULL y model_version=NULL
                conn.execute(text("""
                    INSERT INTO predictions (created_at, model_version, input_data, predicted_class, actual_class, actual_income_usd, probability, latency_ms, source, row_hash)
                    VALUES ('2026-12-04 00:00:00', NULL, '{"age": 30}', NULL, '<=50K', 32000.0, NULL, NULL, 'csv_upload', 'hash_csv_legacy_1')
                """))

                # 3. training_datasets ahora permite row_count = 0 y tiene columnas nuevas
                conn.execute(text("""
                    INSERT INTO training_datasets (filename, uploaded_at, row_count, total_rows, inserted_rows, duplicate_rows, invalid_rows, status)
                    VALUES ('all_bad.csv', '2026-12-04 00:00:00', 0, 5, 0, 0, 5, 'processed')
                """))
                td_cnt = conn.execute(text("SELECT count(*) FROM training_datasets")).scalar()
                self.assertEqual(td_cnt, 2)

                # 4. Qodo #6: Verificar con EXPLAIN QUERY PLAN que el índice de expresión suministra el orden sin TEMP B-TREE
                plan_rows = conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT input_data, actual_class, source FROM predictions "
                        "WHERE actual_class IS NOT NULL "
                        "ORDER BY COALESCE(validated_at, created_at) DESC, id DESC LIMIT 200001"
                    )
                ).fetchall()
                plan_text = " ".join(str(r) for r in plan_rows).upper()
                self.assertIn("IDX_PREDICTIONS_EFFECTIVE_VALIDATED_DESC", plan_text)
                self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plan_text)

            # 5. Qodo #5: Verificar actualización parcial con validated_at presente pero SIN actual_class
            partial_db_path = Path(settings.ARTIFACTS_DIR) / "partial_upgrade_test.db"
            partial_engine = create_engine(
                f"sqlite:///{partial_db_path.as_posix()}",
                connect_args={"check_same_thread": False},
            )
            try:
                with partial_engine.begin() as conn:
                    conn.execute(text("""
                        CREATE TABLE predictions (
                            id INTEGER PRIMARY KEY,
                            created_at DATETIME NOT NULL,
                            model_version VARCHAR(40) NOT NULL,
                            input_data JSON NOT NULL,
                            predicted_class VARCHAR(10) NOT NULL,
                            validated_at DATETIME NULL,
                            probability FLOAT NOT NULL,
                            latency_ms FLOAT NOT NULL
                        )
                    """))
                    conn.execute(text("""
                        INSERT INTO predictions (id, created_at, model_version, input_data, predicted_class, validated_at, probability, latency_ms)
                        VALUES (1, '2026-11-17 00:00:00', 'v20261117002816', '{"age": 41}', '>50K', '2026-11-18 12:00:00', 0.88, 9.5)
                    """))
                upgrade_sqlite_schema(partial_engine)
                with partial_engine.begin() as conn:
                    prow = conn.execute(
                        text("SELECT id, actual_class, validated_at, source FROM predictions WHERE id = 1")
                    ).fetchone()
                    self.assertEqual(prow[0], 1)
                    self.assertIsNone(prow[1])
                    self.assertEqual(str(prow[2]), "2026-11-18 12:00:00")
                    self.assertEqual(prow[3], "prediction")
            finally:
                partial_engine.dispose()
                if partial_db_path.exists():
                    partial_db_path.unlink()
        finally:
            legacy_engine.dispose()
            if legacy_db_path.exists():
                legacy_db_path.unlink()

    def test_29_startup_preserves_explicit_older_model_over_newer_manifest(self):
        """Qodo Finding #3: Verifica que un redeploy con manifiesto empaquetado más nuevo no sobreescriba una versión anterior elegida en BD."""
        import asyncio
        models = [m for m in self.client.get("/api/v1/models").json() if m["can_activate"]]
        self.assertGreaterEqual(len(models), 2)
        older = min(models, key=lambda m: m["model_version"])
        newer = max(models, key=lambda m: m["model_version"])

        # Activar deliberadamente el modelo más antiguo en BD
        r_act = self.client.post(f"/api/v1/models/{older['model_version']}/activate", headers=self.auth_headers)
        self.assertEqual(r_act.status_code, 200)

        # Simular redeploy que restaura active_version.json apuntando al modelo empaquetado más nuevo
        manifest_path = settings.ARTIFACTS_DIR / "active_version.json"
        manifest_path.write_text(
            json.dumps({
                "model_version": newer["model_version"],
                "model_file": f"model_{newer['model_version']}.joblib",
                "metadata_file": f"metadata_{newer['model_version']}.json",
                "threshold": newer["threshold"],
                "published_at": "2026-12-04T23:59:59+00:00",
            }),
            encoding="utf-8",
        )

        async def _run_startup():
            async with lifespan(app):
                pass

        asyncio.run(_run_startup())

        # Debe haberse preservado la elección explícita `older` tanto en memoria, BD y manifiesto reconciliado
        self.assertEqual(ml_service.model_version, older["model_version"])
        reconciled = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(reconciled["model_version"], older["model_version"])
        with SessionLocal() as db:
            active_run = db.query(ModelRun).filter(ModelRun.is_active == True).first()
            self.assertEqual(active_run.model_version, older["model_version"])

    def test_30_upload_rejects_duplicate_headers_overlong_filename_and_hides_db_errors(self):
        """Qodo Findings #4 y #6: Rechaza cabeceras duplicadas/equivalentes, nombres >255 chars y oculta detalles SQL en 500."""
        from unittest.mock import patch

        # A. Cabeceras equivalentes tras normalización ('age' y 'Age', 'education-num' y 'education_num')
        dup_hdr_csv = (
            "age,Age,workclass,education_num,marital_status,occupation,relationship,race,sex,hours_per_week,income\n"
            "35,90,Private,13,Married-civ-spouse,Exec-managerial,Husband,White,Male,40,>50K\n"
        ).encode("utf-8")
        r_dup = self.client.post(
            "/api/v1/train/upload",
            files={"file": ("dup_headers.csv", dup_hdr_csv, "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(r_dup.status_code, 400)
        self.assertIn("duplicadas", r_dup.json()["detail"].lower())

        # B. Nombre de archivo superior a 255 caracteres -> 400 Bad Request
        long_name = ("a" * 252) + ".csv"  # 256 chars
        valid_csv = (
            "age,workclass,education_num,marital_status,occupation,relationship,race,sex,hours_per_week,income\n"
            "37,Private,13,Married-civ-spouse,Exec-managerial,Husband,White,Male,40,>50K\n"
        ).encode("utf-8")
        r_long = self.client.post(
            "/api/v1/train/upload",
            files={"file": (long_name, valid_csv, "text/csv")},
            headers=self.auth_headers,
        )
        self.assertEqual(r_long.status_code, 400)
        self.assertIn("255", r_long.json()["detail"])

        # C. Error inesperado en persistencia -> 500 genérico SIN exponer texto interno SQL
        with patch(
            "app.services.dataset_ingestion_service._bulk_insert_predictions",
            side_effect=RuntimeError("FATAL_INTERNAL_SQL_SECRET_STRING_12345"),
        ):
            r_err = self.client.post(
                "/api/v1/train/upload",
                files={"file": ("db_boom.csv", valid_csv, "text/csv")},
                headers=self.auth_headers,
            )
        self.assertEqual(r_err.status_code, 500)
        self.assertNotIn("FATAL_INTERNAL_SQL_SECRET_STRING_12345", r_err.json()["detail"])

    def test_31_failed_model_switch_compensates_db_active_flag(self):
        """Qodo Findings #8 y #9: Si falla la carga tras commit en activate_model_version, la BD compensa is_active."""
        from unittest.mock import patch

        models = [m for m in self.client.get("/api/v1/models").json() if m["can_activate"]]
        self.assertGreaterEqual(len(models), 2)
        current = next(m for m in models if m["is_serving"])
        other = next(m for m in models if not m["is_serving"])

        orig_load = ml_service.load_active_model

        def fail_on_target(target_version=None, raise_on_missing=False):
            if target_version == other["model_version"] and raise_on_missing:
                raise RuntimeError("Fallo simulado al cargar modelo en memoria durante Hot-Swap")
            return orig_load(target_version=target_version, raise_on_missing=raise_on_missing)

        with patch.object(ml_service, "load_active_model", side_effect=fail_on_target):
            r_fail = self.client.post(
                f"/api/v1/models/{other['model_version']}/activate",
                headers=self.auth_headers,
            )
        self.assertEqual(r_fail.status_code, 500)

        # Verificar que la transacción compensatoria restauró `current` como activo en BD y memoria
        with SessionLocal() as db:
            active_runs = db.query(ModelRun).filter(ModelRun.is_active == True).all()
            self.assertEqual(len(active_runs), 1)
            self.assertEqual(active_runs[0].model_version, current["model_version"])
        self.assertEqual(ml_service.model_version, current["model_version"])

    def test_32_upload_and_retrain_locks_reject_overlapping_operations(self):
        """Qodo Finding #7: Rechaza con 409 Conflict si se solicita reentrenamiento durante una carga CSV o viceversa."""
        from unittest.mock import patch
        from app.routes import train as train_routes

        # A. Upload en progreso -> /retrain responde 409 Conflict
        with patch.object(train_routes._is_uploading_lock, "locked", return_value=True):
            r_ret = self.client.post("/api/v1/retrain", json={}, headers=self.auth_headers)
        self.assertEqual(r_ret.status_code, 409)

        # B. Retrain en progreso -> /train/upload responde 409 Conflict
        valid_csv = (
            "age,workclass,education_num,marital_status,occupation,relationship,race,sex,hours_per_week,income\n"
            "37,Private,13,Married-civ-spouse,Exec-managerial,Husband,White,Male,40,>50K\n"
        ).encode("utf-8")
        with patch.object(train_routes._is_retraining_lock, "locked", return_value=True):
            r_up = self.client.post(
                "/api/v1/train/upload",
                files={"file": ("blocked.csv", valid_csv, "text/csv")},
                headers=self.auth_headers,
            )
        self.assertEqual(r_up.status_code, 409)

    def test_33_manifest_race_during_load_and_bounded_retrain_window(self):
        """Qodo Follow-ups #1, #5 y #6: Autocontenido — verifica race del manifiesto, backoff en fallback y orden por validated_at."""
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        import joblib
        from app.services import retrain_service as rs

        v_old = "v20261117002816"
        v_new = "v20991231235959_test33"
        v_missing = "v20991231235959_missing_test33"

        artifacts_dir = settings.ARTIFACTS_DIR
        src_model = artifacts_dir / f"model_{v_old}.joblib"
        src_meta = artifacts_dir / f"metadata_{v_old}.json"
        new_model = artifacts_dir / f"model_{v_new}.joblib"
        new_meta = artifacts_dir / f"metadata_{v_new}.json"
        manifest_path = artifacts_dir / "active_version.json"

        orig_bytes = manifest_path.read_bytes()
        orig_ver = ml_service.model_version
        orig_joblib_load = joblib.load
        bumped = {"done": False}
        created_pred_ids = []

        # Crear fixture autocontenido de segunda versión de modelo en disco
        shutil.copyfile(src_model, new_model)
        meta_obj = json.loads(src_meta.read_text(encoding="utf-8"))
        meta_obj["model_version"] = v_new
        meta_obj["threshold"] = 0.65
        new_meta.write_text(json.dumps(meta_obj), encoding="utf-8")

        try:
            # 1. Simular cambio concurrente de manifiesto JUSTO durante joblib.load de v_old
            manifest_path.write_text(
                json.dumps({
                    "model_version": v_old,
                    "model_file": f"model_{v_old}.joblib",
                    "metadata_file": f"metadata_{v_old}.json",
                    "threshold": 0.77,
                }),
                encoding="utf-8",
            )

            def racing_load(path, *args, **kwargs):
                res = orig_joblib_load(path, *args, **kwargs)
                if not bumped["done"] and v_old in str(path):
                    bumped["done"] = True
                    manifest_path.write_text(
                        json.dumps({
                            "model_version": v_new,
                            "model_file": f"model_{v_new}.joblib",
                            "metadata_file": f"metadata_{v_new}.json",
                            "threshold": 0.65,
                        }),
                        encoding="utf-8",
                    )
                    st = os.stat(manifest_path)
                    os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
                return res

            with patch.object(joblib, "load", side_effect=racing_load):
                ml_service.load_active_model(target_version=v_old, raise_on_missing=True)

            self.assertIsNone(ml_service._manifest_mtime_ns)
            synced = ml_service.sync_active_model_if_changed()
            self.assertTrue(synced)
            self.assertEqual(ml_service.model_version, v_new)

            # 2. Qodo #1: Si el manifiesto apunta a un artefacto ausente, fallback debe intentar UNA sola vez (no 3x) y aplicar backoff
            manifest_path.write_text(
                json.dumps({
                    "model_version": v_missing,
                    "model_file": f"model_{v_missing}.joblib",
                    "metadata_file": f"metadata_{v_missing}.json",
                    "threshold": 0.77,
                }),
                encoding="utf-8",
            )
            st = os.stat(manifest_path)
            os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 20_000_000))

            with patch.object(ml_service, "load_active_model", wraps=ml_service.load_active_model) as spy_load:
                ml_service.sync_active_model_if_changed()
                self.assertEqual(spy_load.call_count, 1, "Fallback con manifiesto intacto no debe recargar 3 veces")
                self.assertTrue(ml_service.is_fallback)
                # Llamada inmediata subsecuente debe servirse desde memoria por backoff (0 recargas extra)
                second = ml_service.sync_active_model_if_changed()
                self.assertFalse(second)
                self.assertEqual(spy_load.call_count, 1)

            # 3. Qodo #5 y #6: Crear 30 filas autocontenidas; validar una fila antigua al FINAL y confirmar
            # que al acotar la ventana a 25 filas se incluya la recién validada (orden por validated_at DESC)
            base_time = datetime.now(timezone.utc) - timedelta(days=5)
            with SessionLocal() as db:
                # Fila más antigua (creada hace 10 días), inicialmente sin validar
                old_pred = Prediction(
                    created_at=base_time - timedelta(days=5),
                    model_version=v_old,
                    input_data={
                        "age": 88, "workclass": "Private", "education_num": 14,
                        "marital_status": "Married-civ-spouse", "occupation": "Exec-managerial",
                        "relationship": "Husband", "race": "White", "sex": "Male",
                        "capital_gain": 9999.0, "capital_loss": 0.0, "hours_per_week": 50,
                        "native_country": "United-States",
                    },
                    predicted_class=">50K",
                    actual_class=None,
                    validated_at=None,
                    probability=0.95,
                    latency_ms=5.0,
                    source="prediction",
                )
                db.add(old_pred)
                db.flush()
                created_pred_ids.append(old_pred.id)

                # 29 filas posteriores validadas hace 2 días
                for idx in range(29):
                    rec = Prediction(
                        created_at=base_time + timedelta(minutes=idx),
                        model_version=None,
                        input_data={
                            "age": 25 + (idx % 30), "workclass": "Private", "education_num": 10 + (idx % 5),
                            "marital_status": "Married-civ-spouse", "occupation": "Prof-specialty",
                            "relationship": "Husband", "race": "White", "sex": "Male",
                            "capital_gain": 0.0, "capital_loss": 0.0, "hours_per_week": 40,
                            "native_country": "United-States",
                        },
                        predicted_class=None,
                        actual_class=">50K" if idx % 2 == 0 else "<=50K",
                        validated_at=base_time + timedelta(days=3, minutes=idx),
                        probability=None,
                        latency_ms=None,
                        source="csv_upload",
                        row_hash=f"test33_hash_{idx:056d}",
                    )
                    db.add(rec)
                    db.flush()
                    created_pred_ids.append(rec.id)
                db.commit()
                old_pred_id = old_pred.id

            # Validar manualmente HOY la fila antigua (ID más bajo, pero validated_at más reciente)
            patch_resp = self.client.patch(
                f"/api/v1/history/{old_pred_id}/actual",
                json={"actual_income_usd": 75000.0},
                headers=self.auth_headers,
            )
            self.assertEqual(patch_resp.status_code, 200)

            with patch.object(rs, "MAX_TOTAL_VALIDATED_ROWS", 25):
                df_capped, target_capped, n_used, _, _ = rs._load_validated_training_dataframe_from_db()
                self.assertEqual(n_used, 25)
                self.assertEqual(len(df_capped), 25)
                self.assertEqual(len(target_capped), 25)
                # La predicción antigua recién validada (age=88, capital_gain=9999) DEBE estar en la ventana
                self.assertTrue(((df_capped["age"] == 88) & (df_capped["capital_gain"] == 9999.0)).any())
        finally:
            if created_pred_ids:
                with SessionLocal() as db:
                    db.query(Prediction).filter(Prediction.id.in_(created_pred_ids)).delete(synchronize_session=False)
                    db.commit()
            for p_tmp in (new_model, new_meta):
                if p_tmp.exists():
                    p_tmp.unlink()
            manifest_path.write_bytes(orig_bytes)
            st = os.stat(manifest_path)
            os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 30_000_000))
            ml_service.load_active_model(target_version=orig_ver, raise_on_missing=False)

    def test_34_pr7_qodo_quota_stale_hash_cross_process_locks_and_pg_guard(self):
        """Qodo PR #7 (#1, #2, #3, #6, #7): Autocontenido — cuota en validación manual, limpieza de hash fallido, locks cross-process y guard PG."""
        from unittest.mock import MagicMock, patch
        from app.routes import history as history_routes
        from app.routes import train as train_routes
        from app.database import pg_migrations

        # A. Qodo PR #7 #1: Guard de migración PostgreSQL debe fallar con RuntimeError claro si faltan columnas
        fake_engine = MagicMock()
        fake_engine.dialect.name = "postgresql"
        fake_conn = MagicMock()
        fake_engine.connect.return_value.__enter__.return_value = fake_conn
        fake_engine.begin.side_effect = PermissionError("permission denied for table predictions")
        with patch.object(
            pg_migrations,
            "_inspect_pg_schema_gaps",
            return_value={"predictions_missing": {"actual_class", "validated_at"}},
        ):
            with self.assertRaises(RuntimeError) as ctx:
                pg_migrations.ensure_postgres_schema_migrated(fake_engine, settings.REPO_ROOT)
            self.assertIn("migration_evaluacion_final.sql", str(ctx.exception))

        # B. Qodo PR #7 #7: Si compute_record_hash falla al cambiar actual_class, row_hash se limpia a None (no queda obsoleto)
        created_ids = []
        try:
            with SessionLocal() as db:
                p_rec = Prediction(
                    model_version="v20261117002816",
                    input_data={
                        "age": 43, "workclass": "Private", "education_num": 13,
                        "marital_status": "Married-civ-spouse", "occupation": "Exec-managerial",
                        "relationship": "Husband", "race": "White", "sex": "Male",
                        "capital_gain": 0.0, "capital_loss": 0.0, "hours_per_week": 40,
                        "native_country": "United-States",
                    },
                    predicted_class=">50K",
                    actual_class=">50K",
                    row_hash="stale_old_hash_value_0000000000000000000000000000000000000000000",
                    probability=0.91,
                    latency_ms=4.0,
                    source="prediction",
                )
                p_unval = Prediction(
                    model_version="v20261117002816",
                    input_data=p_rec.input_data,
                    predicted_class="<=50K",
                    actual_class=None,
                    row_hash=None,
                    probability=0.12,
                    latency_ms=4.0,
                    source="prediction",
                )
                db.add_all([p_rec, p_unval])
                db.commit()
                db.refresh(p_rec)
                db.refresh(p_unval)
                created_ids.extend([p_rec.id, p_unval.id])

            with patch.object(history_routes, "compute_record_hash", side_effect=ValueError("hash failure")):
                r_hash = self.client.patch(
                    f"/api/v1/history/{p_rec.id}/actual",
                    json={"actual_class": "<=50K"},
                    headers=self.auth_headers,
                )
            self.assertEqual(r_hash.status_code, 200)
            with SessionLocal() as db:
                refreshed = db.query(Prediction).filter(Prediction.id == p_rec.id).first()
                self.assertEqual(refreshed.actual_class, "<=50K")
                self.assertIsNone(refreshed.row_hash, "El hash obsoleto debió limpiarse a None al fallar el recálculo")

            # C. Qodo PR #7 #2: Validación manual rechaza con 400 cuando se alcanza MAX_TOTAL_VALIDATED_ROWS
            with patch.object(history_routes, "MAX_TOTAL_VALIDATED_ROWS", 1):
                r_quota = self.client.patch(
                    f"/api/v1/history/{p_unval.id}/actual",
                    json={"actual_class": ">50K"},
                    headers=self.auth_headers,
                )
            self.assertEqual(r_quota.status_code, 400)
            self.assertIn("cuota", r_quota.json()["detail"].lower())

            # D. Qodo PR #7 #6: Bloqueo cross-process impide solapamiento upload <-> retrain entre workers
            xp_upload_handle = train_routes._acquire_cross_process_lock("mlops_upload", train_routes.PG_UPLOAD_LOCK_KEY, blocking=False)
            self.assertIsNotNone(xp_upload_handle)
            try:
                r_ret_blocked = self.client.post("/api/v1/retrain", json={}, headers=self.auth_headers)
                self.assertEqual(r_ret_blocked.status_code, 409)
            finally:
                train_routes._release_cross_process_lock(xp_upload_handle)

            xp_retrain_handle = train_routes._acquire_cross_process_lock("mlops_retrain", train_routes.PG_RETRAIN_LOCK_KEY, blocking=False)
            self.assertIsNotNone(xp_retrain_handle)
            try:
                valid_csv = (
                    "age,workclass,education_num,marital_status,occupation,relationship,race,sex,hours_per_week,income\n"
                    "37,Private,13,Married-civ-spouse,Exec-managerial,Husband,White,Male,40,>50K\n"
                ).encode("utf-8")
                r_up_blocked = self.client.post(
                    "/api/v1/train/upload",
                    files={"file": ("blocked_xp.csv", valid_csv, "text/csv")},
                    headers=self.auth_headers,
                )
                self.assertEqual(r_up_blocked.status_code, 409)
            finally:
                train_routes._release_cross_process_lock(xp_retrain_handle)
        finally:
            if created_ids:
                with SessionLocal() as db:
                    db.query(Prediction).filter(Prediction.id.in_(created_ids)).delete(synchronize_session=False)
                    db.commit()

    def test_35_pr7_qodo_followup_pg_tables_index_legacy_and_startup_failfast(self):
        """Qodo PR #7 Follow-ups (#1, #2, #4, #5): Tablas PG ausentes, índice único parcial CSV, columnas IA faltantes y fail-fast en lifespan."""
        import asyncio
        from unittest.mock import MagicMock, patch
        from app import main as main_module
        from app.database import pg_migrations

        def _make_fake_conn(col_rows, idx_rows, rls_rows=None, pol_rows=None):
            conn = MagicMock()
            present_tbls = sorted({r[0] for r in col_rows})
            if rls_rows is None:
                rls_rows = [(t, True) for t in present_tbls]
            if pol_rows is None:
                pol_rows = [
                    (t, f"service_access_{t}", "PERMISSIVE", ["public"], "ALL", "true", "true")
                    for t in present_tbls
                ]

            def _exec(stmt, *args, **kwargs):
                sql_str = str(stmt)
                res = MagicMock()
                if "information_schema.columns" in sql_str:
                    res.fetchall.return_value = col_rows
                elif "pg_index" in sql_str:
                    res.fetchall.return_value = idx_rows
                elif "relrowsecurity" in sql_str:
                    res.fetchall.return_value = rls_rows
                elif "pg_policies" in sql_str:
                    res.fetchall.return_value = pol_rows
                else:
                    res.fetchall.return_value = []
                return res
            conn.execute.side_effect = _exec
            return conn

        # 1. Finding #1a: Base PostgreSQL completamente vacía -> debe detectar las 3 tablas ausentes
        empty_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn([], []))
        self.assertEqual(
            empty_gaps.get("missing_tables"),
            {"model_runs", "predictions", "training_datasets"},
        )

        # 2. Finding #1b: Base PostgreSQL parcialmente inicializada (falta solo training_datasets)
        mr_full_cols = [
            ("model_runs", c, "NO") for c in pg_migrations.REQUIRED_MODEL_RUNS_COLS
        ]
        pred_full_cols = [
            ("predictions", "id", "NO"),
            ("predictions", "created_at", "NO"),
            ("predictions", "model_version", "YES"),
            ("predictions", "input_data", "NO"),
            ("predictions", "predicted_class", "YES"),
            ("predictions", "actual_class", "YES"),
            ("predictions", "actual_income_usd", "YES"),
            ("predictions", "validated_at", "YES"),
            ("predictions", "probability", "YES"),
            ("predictions", "latency_ms", "YES"),
            ("predictions", "source", "NO"),
            ("predictions", "row_hash", "YES"),
        ]
        # (tablename, indexname, indisunique, indisvalid, indisready, indexdef)
        full_valid_indexes = [
            (
                "model_runs",
                "uq_model_runs_single_active",
                True,
                True,
                True,
                "CREATE UNIQUE INDEX uq_model_runs_single_active ON public.model_runs USING btree (is_active) WHERE (is_active = true)",
            ),
            (
                "model_runs",
                "idx_model_runs_is_active",
                False,
                True,
                True,
                "CREATE INDEX idx_model_runs_is_active ON public.model_runs USING btree (is_active) WHERE (is_active = true)",
            ),
            (
                "predictions",
                "idx_predictions_created_at_desc",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_created_at_desc ON public.predictions USING btree (created_at DESC)",
            ),
            (
                "predictions",
                "idx_predictions_model_version",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_model_version ON public.predictions USING btree (model_version)",
            ),
            (
                "predictions",
                "idx_predictions_source",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_source ON public.predictions USING btree (source)",
            ),
            (
                "predictions",
                "idx_predictions_actual_class_not_null",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_actual_class_not_null ON public.predictions USING btree (id) WHERE (actual_class IS NOT NULL)",
            ),
            (
                "predictions",
                "idx_predictions_effective_validated_desc",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_effective_validated_desc ON public.predictions USING btree (COALESCE(validated_at, created_at) DESC, id DESC) WHERE (actual_class IS NOT NULL)",
            ),
            (
                "predictions",
                "idx_predictions_row_hash",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_row_hash ON public.predictions USING btree (row_hash) WHERE (row_hash IS NOT NULL)",
            ),
            (
                "predictions",
                "idx_predictions_input_data_gin",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_input_data_gin ON public.predictions USING gin (input_data)",
            ),
            (
                "predictions",
                "uq_predictions_csv_row_hash",
                True,
                True,
                True,
                "CREATE UNIQUE INDEX uq_predictions_csv_row_hash ON public.predictions USING btree (row_hash) "
                "WHERE (((source)::text = 'csv_upload'::text) AND (row_hash IS NOT NULL))",
            ),
        ]
        partial_table_gaps = pg_migrations._inspect_pg_schema_gaps(
            _make_fake_conn(mr_full_cols + pred_full_cols, full_valid_indexes)
        )
        self.assertEqual(partial_table_gaps.get("missing_tables"), {"training_datasets"})

        # 2b. Qodo Follow-up #6: Tabla model_runs existente pero incompleta (sin is_active ni metrics) debe fallar en arranque
        incomplete_mr_cols = [
            ("model_runs", c, "NO")
            for c in pg_migrations.REQUIRED_MODEL_RUNS_COLS
            if c not in ("is_active", "metrics")
        ]
        td_full_cols = [
            ("training_datasets", c, "NO") for c in pg_migrations.REQUIRED_TRAINING_DATASETS_COLS
        ]
        mr_gaps = pg_migrations._inspect_pg_schema_gaps(
            _make_fake_conn(incomplete_mr_cols + pred_full_cols + td_full_cols, full_valid_indexes)
        )
        self.assertEqual(mr_gaps.get("model_runs_missing"), {"is_active", "metrics"})
        fake_mr_engine = MagicMock()
        fake_mr_engine.dialect.name = "postgresql"
        fake_mr_engine.connect.return_value.__enter__.return_value = _make_fake_conn(
            incomplete_mr_cols + pred_full_cols + td_full_cols, full_valid_indexes
        )
        with self.assertRaises(RuntimeError) as ctx_mr:
            pg_migrations.ensure_postgres_schema_migrated(fake_mr_engine, settings.REPO_ROOT)
        self.assertIn("model_runs_missing", str(ctx_mr.exception))
        self.assertIn("is_active", str(ctx_mr.exception))

        # 2c. Qodo Follow-up #1: Instalación parcial (falta training_datasets + predictions heredada sin source)
        # debe ejecutar en UNA sola transacción atómica: tabla faltante -> migration_evaluacion_final.sql -> schema.sql
        captured_batches = []
        inspect_states = iter([
            {"missing_tables": {"training_datasets"}, "predictions_missing": {"source"}, "predictions_missing_indexes": {"uq_predictions_csv_row_hash"}},
            {},
        ])
        fake_partial_engine = MagicMock()
        fake_partial_engine.dialect.name = "postgresql"
        fake_partial_engine.connect.return_value.__enter__.return_value = MagicMock()
        with patch.object(pg_migrations, "_inspect_pg_schema_gaps", side_effect=lambda _c: next(inspect_states)), \
             patch.object(pg_migrations, "_execute_pg_sql_scripts", side_effect=lambda _e, scripts: captured_batches.append(scripts)):
            pg_migrations.ensure_postgres_schema_migrated(fake_partial_engine, settings.REPO_ROOT)
        self.assertEqual(len(captured_batches), 1, "Todos los pasos deben ejecutarse en una única transacción atómica")
        executed_scripts = [sql for _, sql in captured_batches[0]]
        self.assertEqual(len(executed_scripts), 3)
        self.assertIn("CREATE TABLE IF NOT EXISTS training_datasets", executed_scripts[0])
        self.assertNotIn("idx_predictions_source", executed_scripts[0], "Paso 1 no debe crear índices sobre predictions heredada")
        self.assertIn("ADD COLUMN IF NOT EXISTS source", executed_scripts[1])
        self.assertIn("ENABLE ROW LEVEL SECURITY", executed_scripts[2])

        # 2d. Qodo Final Follow-up #1 (Restart safety): Si faltan índices base o RLS tras un fallo de schema.sql,
        # el primer arranque Y un segundo reinicio consecutivo deben ambos detectar los gaps, reintentar schema.sql y abortar
        all_cols = mr_full_cols + pred_full_cols + td_full_cols
        only_csv_idx = [row for row in full_valid_indexes if row[1] == "uq_predictions_csv_row_hash"]
        incomplete_replay_conn = _make_fake_conn(
            all_cols,
            only_csv_idx,
            rls_rows=[("model_runs", False), ("predictions", False), ("training_datasets", False)],
            pol_rows=[],
        )
        replay_gaps = pg_migrations._inspect_pg_schema_gaps(incomplete_replay_conn)
        self.assertIn("base_indexes_missing", replay_gaps)
        self.assertIn("uq_model_runs_single_active", replay_gaps["base_indexes_missing"])
        self.assertIn("idx_predictions_row_hash", replay_gaps["base_indexes_missing"])
        self.assertIn("rls_disabled_tables", replay_gaps)
        self.assertIn("rls_missing_policies", replay_gaps)

        fake_restart_engine = MagicMock()
        fake_restart_engine.dialect.name = "postgresql"
        fake_restart_engine.connect.return_value.__enter__.return_value = incomplete_replay_conn
        replay_attempts = []

        def _failing_replay(_e, scripts):
            replay_attempts.append([lbl for lbl, _ in scripts])
            raise PermissionError("must be owner of table predictions for RLS")

        with patch.object(pg_migrations, "_execute_pg_sql_scripts", side_effect=_failing_replay):
            # Intento 1 (arranque inicial)
            with self.assertRaises(RuntimeError) as ctx_r1:
                pg_migrations.ensure_postgres_schema_migrated(fake_restart_engine, settings.REPO_ROOT)
            self.assertIsInstance(ctx_r1.exception.__cause__, PermissionError)
            # Intento 2 (reinicio posterior contra el mismo estado sin índices base/RLS)
            with self.assertRaises(RuntimeError) as ctx_r2:
                pg_migrations.ensure_postgres_schema_migrated(fake_restart_engine, settings.REPO_ROOT)
            self.assertIsInstance(ctx_r2.exception.__cause__, PermissionError)

        self.assertEqual(len(replay_attempts), 2, "El reinicio debe reintentar schema.sql y nunca aceptar el esquema incompleto")
        self.assertIn("schema.sql", replay_attempts[0])
        self.assertIn("schema.sql", replay_attempts[1])

        # 2e. Qodo Follow-up #7: Índice con el mismo nombre 'uq_model_runs_single_active' pero definición
        # errónea (no-unique o sin WHERE is_active = true) debe detectarse como incompatible y reemplazarse con DROP INDEX
        bad_single_active_indexes = [
            (
                "model_runs",
                "uq_model_runs_single_active",
                False,
                True,
                True,
                "CREATE INDEX uq_model_runs_single_active ON public.model_runs USING btree (is_active)",
            )
            if row[1] == "uq_model_runs_single_active" else row
            for row in full_valid_indexes
        ]
        bad_idx_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, bad_single_active_indexes))
        self.assertIn("uq_model_runs_single_active", bad_idx_gaps.get("incompatible_indexes", set()))
        self.assertIn("uq_model_runs_single_active", bad_idx_gaps.get("base_indexes_missing", set()))

        repair_batches = []
        repair_states = iter([bad_idx_gaps, {}])
        with patch.object(pg_migrations, "_inspect_pg_schema_gaps", side_effect=lambda _c: next(repair_states)), \
             patch.object(pg_migrations, "_execute_pg_sql_scripts", side_effect=lambda _e, scripts: repair_batches.append(scripts)):
            pg_migrations.ensure_postgres_schema_migrated(fake_partial_engine, settings.REPO_ROOT)
        self.assertEqual(len(repair_batches), 1)
        repair_sqls = "\n".join(sql for _, sql in repair_batches[0])
        self.assertIn("DROP INDEX IF EXISTS uq_model_runs_single_active;", repair_sqls)
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS uq_model_runs_single_active", repair_sqls)

        # 2f. Qodo Follow-up #8: Política ajena de solo lectura o política service_access_* con cmd='SELECT'
        # NO debe satisfacer la verificación RLS y debe reemplazarse con DROP POLICY antes de schema.sql
        readonly_unrelated_pols = [
            ("model_runs", "service_access_model_runs", "PERMISSIVE", ["public"], "ALL", "true", "true"),
            ("predictions", "readonly_public_predictions", "PERMISSIVE", ["public"], "SELECT", "true", None),
            ("training_datasets", "service_access_training_datasets", "PERMISSIVE", ["public"], "SELECT", "true", None),
        ]
        pol_gaps = pg_migrations._inspect_pg_schema_gaps(
            _make_fake_conn(all_cols, full_valid_indexes, pol_rows=readonly_unrelated_pols)
        )
        self.assertEqual(pol_gaps.get("rls_missing_policies"), {"predictions"})
        self.assertEqual(pol_gaps.get("rls_incompatible_policies"), {"training_datasets"})

        pol_repair_batches = []
        pol_states = iter([pol_gaps, {}])
        with patch.object(pg_migrations, "_inspect_pg_schema_gaps", side_effect=lambda _c: next(pol_states)), \
             patch.object(pg_migrations, "_execute_pg_sql_scripts", side_effect=lambda _e, scripts: pol_repair_batches.append(scripts)):
            pg_migrations.ensure_postgres_schema_migrated(fake_partial_engine, settings.REPO_ROOT)
        pol_repair_sql = "\n".join(sql for _, sql in pol_repair_batches[0])
        self.assertIn("DROP POLICY IF EXISTS service_access_training_datasets ON training_datasets;", pol_repair_sql)
        self.assertIn("CREATE POLICY service_access_predictions ON predictions FOR ALL", pol_repair_sql)

        # 2g. Qodo Follow-up #9: Ausencia de idx_predictions_row_hash debe producir gap y disparar replay de schema.sql
        without_row_hash_idx = [row for row in full_valid_indexes if row[1] != "idx_predictions_row_hash"]
        row_hash_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, without_row_hash_idx))
        self.assertEqual(row_hash_gaps.get("base_indexes_missing"), {"idx_predictions_row_hash"})

        # 2h. Qodo Follow-up #1 (Unique en índice ordinario): Un índice UNIQUE con nombre idx_predictions_source
        # o idx_predictions_model_version debe rechazarse como incompatible y reemplazarse con DROP INDEX
        unique_source_indexes = [
            (
                "predictions",
                "idx_predictions_source",
                True,
                True,
                True,
                "CREATE UNIQUE INDEX idx_predictions_source ON public.predictions USING btree (source)",
            )
            if row[1] == "idx_predictions_source" else row
            for row in full_valid_indexes
        ]
        uq_src_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, unique_source_indexes))
        self.assertIn("idx_predictions_source", uq_src_gaps.get("incompatible_indexes", set()))
        self.assertIn("idx_predictions_source", uq_src_gaps.get("base_indexes_missing", set()))

        # 2i. Qodo Follow-up #8 (Índices parciales sin predicado WHERE): idx_predictions_row_hash e idx_model_runs_is_active
        # sin su cláusula WHERE deben rechazarse como incompatibles y reemplazarse
        unfiltered_partial_indexes = []
        for row in full_valid_indexes:
            if row[1] == "idx_predictions_row_hash":
                unfiltered_partial_indexes.append(
                    ("predictions", "idx_predictions_row_hash", False, True, True, "CREATE INDEX idx_predictions_row_hash ON public.predictions USING btree (row_hash)")
                )
            elif row[1] == "idx_model_runs_is_active":
                unfiltered_partial_indexes.append(
                    ("model_runs", "idx_model_runs_is_active", False, True, True, "CREATE INDEX idx_model_runs_is_active ON public.model_runs USING btree (is_active)")
                )
            else:
                unfiltered_partial_indexes.append(row)
        unfiltered_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, unfiltered_partial_indexes))
        self.assertEqual(
            unfiltered_gaps.get("incompatible_indexes"),
            {"idx_predictions_row_hash", "idx_model_runs_is_active"},
        )

        # 2j. Qodo Follow-up #9 (Política en otro esquema): schema.sql debe filtrar pg_policies por schemaname = current_schema()
        schema_sql_text = (settings.REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
        for tbl, pol in pg_migrations.EXPECTED_SERVICE_POLICIES.items():
            self.assertIn(
                f"schemaname = current_schema() AND tablename = '{tbl}' AND policyname = '{pol}'",
                schema_sql_text,
            )

        # 2k. Qodo Follow-up #10 (Colisión de nombre de índice en tabla ajena): debe abortar sin intentar DROP/CREATE
        colliding_indexes = [row for row in full_valid_indexes if row[1] != "idx_predictions_source"] + [
            (
                "legacy_unrelated_table",
                "idx_predictions_source",
                False,
                True,
                True,
                "CREATE INDEX idx_predictions_source ON public.legacy_unrelated_table USING btree (source)",
            )
        ]
        collision_conn = _make_fake_conn(all_cols, colliding_indexes)
        collision_gaps = pg_migrations._inspect_pg_schema_gaps(collision_conn)
        self.assertIn("index_name_collisions", collision_gaps)
        self.assertTrue(any("legacy_unrelated_table" in c for c in collision_gaps["index_name_collisions"]))

        fake_collision_engine = MagicMock()
        fake_collision_engine.dialect.name = "postgresql"
        fake_collision_engine.connect.return_value.__enter__.return_value = collision_conn
        with patch.object(pg_migrations, "_execute_pg_sql_scripts") as mock_exec_scripts:
            with self.assertRaises(RuntimeError) as ctx_col:
                pg_migrations.ensure_postgres_schema_migrated(fake_collision_engine, settings.REPO_ROOT)
            self.assertIn("legacy_unrelated_table", str(ctx_col.exception))
            self.assertIn("idx_predictions_source", str(ctx_col.exception))
            mock_exec_scripts.assert_not_called()

        # 3. Finding #5 + Follow-up #5: Validación estricta del índice único parcial CSV
        base_only_indexes = [row for row in full_valid_indexes if row[1] != "uq_predictions_csv_row_hash"]
        missing_idx_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, base_only_indexes))
        self.assertEqual(
            missing_idx_gaps.get("predictions_missing_indexes"),
            {"uq_predictions_csv_row_hash"},
        )
        # Un índice único más restrictivo (con condición extra actual_class = '>50K') NO es compatible y debe rechazarse
        stricter_idx = base_only_indexes + [
            (
                "predictions",
                "uq_predictions_csv_row_hash_strict",
                True,
                True,
                True,
                "CREATE UNIQUE INDEX uq_predictions_csv_row_hash_strict ON public.predictions USING btree (row_hash) "
                "WHERE (((source)::text = 'csv_upload'::text) AND (row_hash IS NOT NULL) AND ((actual_class)::text = '>50K'::text))",
            )
        ]
        stricter_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, stricter_idx))
        self.assertEqual(
            stricter_gaps.get("predictions_missing_indexes"),
            {"uq_predictions_csv_row_hash"},
        )
        # Disyunción OR también debe rechazarse
        self.assertFalse(
            pg_migrations._has_csv_row_hash_unique_index([
                "CREATE UNIQUE INDEX uq_or ON public.predictions USING btree (row_hash) "
                "WHERE (((source)::text = 'csv_upload'::text) OR (row_hash IS NOT NULL))"
            ])
        )
        # Índice único completo o más amplio sobre (row_hash) sí es inferible por PostgreSQL
        self.assertTrue(
            pg_migrations._has_csv_row_hash_unique_index([
                "CREATE UNIQUE INDEX uq_all ON public.predictions USING btree (row_hash)"
            ])
        )
        self.assertTrue(
            pg_migrations._has_csv_row_hash_unique_index([
                "CREATE UNIQUE INDEX uq_nn ON public.predictions USING btree (row_hash) WHERE (row_hash IS NOT NULL)"
            ])
        )
        # Con todos los índices base + RLS + índice único parcial estándar de Supabase, no debe haber gaps
        complete_gaps = pg_migrations._inspect_pg_schema_gaps(_make_fake_conn(all_cols, full_valid_indexes))
        self.assertEqual(complete_gaps, {})

        # 4. Finding #4: Esquema heredado sin una columna de IA (ej. model_version) -> SQL debe agregarla antes de DROP NOT NULL
        mig_sql = (settings.REPO_ROOT / "db" / "migration_evaluacion_final.sql").read_text(encoding="utf-8")
        for ai_col in ("model_version", "predicted_class", "probability", "latency_ms"):
            add_pos = mig_sql.find(f"ADD COLUMN IF NOT EXISTS {ai_col}")
            drop_pos = mig_sql.find(f"ALTER COLUMN {ai_col} DROP NOT NULL")
            self.assertGreater(add_pos, -1, f"Falta ADD COLUMN IF NOT EXISTS {ai_col} en migration_evaluacion_final.sql")
            self.assertGreater(drop_pos, add_pos, f"ALTER COLUMN {ai_col} DROP NOT NULL debe ir después de ADD COLUMN IF NOT EXISTS")

        # Si falta una columna base no auto-migrable (ej. input_data), el mensaje distingue esquema incompatible
        fake_engine = MagicMock()
        fake_engine.dialect.name = "postgresql"
        fake_engine.connect.return_value.__enter__.return_value = MagicMock()
        fake_engine.begin.side_effect = PermissionError("denied")
        with patch.object(
            pg_migrations,
            "_inspect_pg_schema_gaps",
            return_value={"predictions_missing": {"input_data"}},
        ):
            with self.assertRaises(RuntimeError) as ctx_legacy:
                pg_migrations.ensure_postgres_schema_migrated(fake_engine, settings.REPO_ROOT)
            self.assertIn("incompatible", str(ctx_legacy.exception).lower())

        # 5. Finding #2: Errores no-RuntimeError (ej. OSError en inspección/lectura SQL) deben abortar lifespan preservando excepción
        from unittest.mock import PropertyMock

        async def _run_lifespan():
            async with main_module.lifespan(main_module.app):
                pass

        fake_pg_engine = MagicMock()
        fake_pg_engine.dialect.name = "postgresql"
        fake_pg_engine.connect.return_value.__enter__.return_value = MagicMock()
        with patch.object(type(main_module.settings), "DATABASE_URL", new_callable=PropertyMock, return_value="postgresql://fake/db"), \
             patch.object(main_module, "engine", fake_pg_engine), \
             patch.object(main_module, "ensure_postgres_schema_migrated", side_effect=OSError("I/O error reading SQL")):
            with self.assertRaises(OSError) as ctx_io:
                asyncio.run(_run_lifespan())
            self.assertIn("I/O error reading SQL", str(ctx_io.exception))


if __name__ == "__main__":
    unittest.main()
