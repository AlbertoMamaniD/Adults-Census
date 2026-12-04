"""
TEST_PLAYWRIGHT_E2E.PY — Prueba End-to-End Real en Navegador Chromium (Playwright)
Verifica de punta a punta en el navegador real (Backend FastAPI + Frontend Web):
  1. Login JWT desde el modal de la interfaz.
  2. Métricas iniciales del modelo base (v20261117002816, MCC=0.6192, θ=77.0%).
  3. Carga CSV #1 (5.000 filas) -> directo en BD sin archivos en disco.
  4. Carga CSV #2 (200 filas: 120 nuevas, 30 duplicadas, 50 inválidas) -> reporte exacto en UI.
  5. Predicciones IA (/predict) + Validación Humana del Resultado REAL (en dictamen y en Historial).
  6. Reentrenamiento exclusivo desde BD (excluye predicciones sin validar) + WebSocket en vivo.
  7. Cambio REAL de métricas en pantalla sin F5 tras el reentrenamiento.
  8. Alternancia (Hot-Swap) entre versiones de modelos desde la tabla y el selector en tiempo real,
     verificando que las métricas y el umbral cambien instantáneamente en ambos sentidos.
  9. Cero errores JavaScript en consola y cero archivos creados en data/.
"""

import http.server
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ARTIFACTS_SRC = REPO_ROOT / "artifacts"
FRONTEND_DIR = REPO_ROOT / "frontend"
DATA_DIR = REPO_ROOT / "data"
CSV_DIR = Path(r"C:\Users\Usuario\Downloads\CSVS_EVALUACION_FINAL")
SCREENSHOTS_DIR = Path(r"C:\Users\Usuario\.gemini\antigravity\brain\92719b2e-9d08-467e-a48e-f908c18ca6ba\scratch\playwright_screenshots")
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def log_message(self, format, *args):
        pass


def start_frontend_server(port: int):
    httpd = socketserver.TCPServer(("127.0.0.1", port), QuietHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


def wait_for_http(url: str, timeout_s: float = 25.0):
    deadline = time.time() + timeout_s
    last_err = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception as exc:
            last_err = exc
        time.sleep(0.35)
    raise RuntimeError(f"Servidor no respondió en {url}: {last_err}")


def normalize_num_str(txt: str) -> str:
    return txt.replace(".", "").replace(",", "").replace(" ", "").strip()


def run_playwright_e2e():
    # Preparar entorno aislado (artefactos + SQLite) para no ensuciar Supabase ni artifacts reales
    tmp_dir = Path(tempfile.mkdtemp(prefix="pw_e2e_"))
    for fn in [
        "model_v20261117002816.joblib",
        "metadata_v20261117002816.json",
        "active_version.json",
        "model_latest.joblib",
        "metadata_latest.json",
    ]:
        shutil.copyfile(ARTIFACTS_SRC / fn, tmp_dir / fn)

    backend_port = 8011
    frontend_port = 3011
    data_files_before = sorted(p.name for p in DATA_DIR.iterdir())

    env = os.environ.copy()
    env["ENV"] = "testing"
    env["TESTING"] = "1"
    env["ARTIFACTS_DIR"] = str(tmp_dir)
    env["SUPABASE_DB_URL"] = f"sqlite:///{(tmp_dir / 'pw_e2e.db').as_posix()}"
    env["ADMIN_USERNAME"] = "analyst_admin"
    env["ADMIN_PASSWORD"] = "dev_auth_token"

    backend_log_path = tmp_dir / "backend.log"
    backend_log_file = open(backend_log_path, "w", encoding="utf-8")

    # Iniciar Backend FastAPI real en puerto 8000 (escribiendo logs a archivo para evitar pipe deadlock en Windows)
    backend_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(backend_port),
        ],
        cwd=str(REPO_ROOT / "backend"),
        env=env,
        stdout=backend_log_file,
        stderr=subprocess.STDOUT,
    )

    frontend_httpd = start_frontend_server(frontend_port)
    console_errors = []
    page_errors = []

    try:
        wait_for_http(f"http://127.0.0.1:{backend_port}/health", timeout_s=30)
        wait_for_http(f"http://127.0.0.1:{frontend_port}/public/index.html", timeout_s=10)
        print(f"[OK] Backend ({backend_port}) y Frontend ({frontend_port}) arriba.")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.add_init_script(f"window.API_BASE_URL = 'http://127.0.0.1:{backend_port}';")

            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1. Abrir la app
            page.goto(f"http://127.0.0.1:{frontend_port}/public/index.html", wait_until="networkidle")
            page.wait_for_selector("#auth-btn", timeout=10000)
            print("[1/8] App cargada en Chromium.")

            # 2. Iniciar sesión desde el modal UI
            page.click("#auth-btn")
            page.wait_for_selector("#login-modal:not(.hidden)", timeout=5000)
            page.fill("#login-username", "analyst_admin")
            page.fill("#login-password", "dev_auth_token")
            page.click("#login-submit-btn")
            page.wait_for_selector("#login-modal", state="hidden", timeout=8000)
            print("[2/8] Login JWT completado en UI.")

            # 3. Revisar métricas iniciales (modelo campeón v20261117002816)
            page.click("button[data-tab='metrics']")
            page.wait_for_function(
                "() => document.querySelector('#cm-model-tag')?.textContent?.trim() === 'v20261117002816'",
                timeout=10000,
            )
            init_ver = (page.locator("#cm-model-tag").text_content() or "").strip()
            init_mcc = page.locator("#kpi-mcc").inner_text().strip()
            init_thresh = page.locator("#kpi-threshold").inner_text().strip()
            init_cm_title = page.locator("#cm-eval-title").inner_text().strip()
            print(f"[3/8] Métricas iniciales -> version={init_ver}, MCC={init_mcc}, θ={init_thresh}, title='{init_cm_title}'")
            assert init_ver == "v20261117002816", f"Versión inicial inesperada: {init_ver}"
            assert init_mcc == "0.6192", f"MCC inicial inesperado: {init_mcc}"
            assert init_thresh == "77.0%", f"Umbral inicial inesperado: {init_thresh}"
            page.screenshot(path=str(SCREENSHOTS_DIR / "1_metrics_inicial.png"), full_page=True)

            # 4. Ir a Reentrenamiento y cargar CSV #1 (5000 filas) + CSV #2 (200 filas: 120 val, 30 dup, 50 inv)
            page.click("button[data-tab='retrain']")
            page.wait_for_selector("#csv-file-input", state="attached", timeout=5000)

            page.set_input_files("#csv-file-input", str(CSV_DIR / "pizarra_1_inicial_5000_filas.csv"))
            page.wait_for_function(
                "() => (document.querySelector('#upload-status')?.textContent || '').includes('5000 filas')",
                timeout=30000,
            )
            page.wait_for_function(
                "() => document.querySelector('#stat-trainable-records')?.textContent?.replace(/[.,\\s]/g, '') === '5000'",
                timeout=10000,
            )
            stat_after_1 = normalize_num_str(page.locator("#stat-trainable-records").inner_text())
            print(f"[4a/8] Carga 1 completada -> trainable_records en UI = {stat_after_1}")
            assert stat_after_1 == "5000", f"Esperado 5000 en UI, obtenido {stat_after_1}"

            page.set_input_files("#csv-file-input", str(CSV_DIR / "pizarra_2_lote_200_filas_120val_30dup_50inv.csv"))
            page.wait_for_function(
                "() => (document.querySelector('#upload-status')?.textContent || '').includes('Se enviaron 200 filas para carga')",
                timeout=30000,
            )
            report_text = page.locator("#upload-status").inner_text()
            assert "Se cargaron exitosamente 120 filas" in report_text, report_text
            assert "30 filas no fueron cargadas por duplicidad" in report_text, report_text
            assert "50 filas eran inválidas" in report_text, report_text
            page.wait_for_function(
                "() => document.querySelector('#stat-trainable-records')?.textContent?.replace(/[.,\\s]/g, '') === '5120'",
                timeout=10000,
            )
            print("[4b/8] Carga 2 (200 = 120 válidas + 30 duplicadas + 50 inválidas) verificada en UI -> Total BD = 5120.")
            page.screenshot(path=str(SCREENSHOTS_DIR / "2_carga_csv_reporte_200.png"), full_page=True)

            # 5. Hacer 3 predicciones IA: validar 1 desde Predictor, 1 desde Historial y dejar 1 pendiente (excluida)
            page.click("button[data-tab='predictor']")
            page.wait_for_selector("#btn-sample-solvent", timeout=5000)

            # Predicción 1: Solvente (cargar formulario -> confirmar envío con Emitir Dictamen -> confirmar REAL >50K)
            page.click("#btn-sample-solvent")
            page.click("#btn-predict")
            page.wait_for_selector("#predict-validation-box:not(.hidden)", timeout=10000)
            page.click("#btn-confirm-real-pos")
            page.wait_for_function(
                "() => (document.querySelector('#predict-actual-badge')?.textContent || '').includes('REAL: >50K')",
                timeout=8000,
            )

            # Predicción 2: Riesgo (cargar formulario -> enviar con Emitir Dictamen -> se validará en Historial)
            page.click("#btn-sample-risk")
            page.click("#btn-predict")
            page.wait_for_function(
                "() => (document.querySelector('#predict-actual-badge')?.textContent || '').includes('Pendiente')",
                timeout=8000,
            )

            # Predicción 3: Otra evaluación (se quedará SIN validar para verificar exclusión)
            page.fill("#age", "37")
            page.click("#btn-predict")
            page.wait_for_timeout(800)

            # Ir al Historial, filtrar solo predicciones IA y validar la 2da a mano
            page.click("button[data-tab='history']")
            page.wait_for_selector("#history-filter-source", timeout=5000)
            page.select_option("#history-filter-source", "prediction")
            page.wait_for_function(
                "() => document.querySelectorAll('#history-tbody tr[data-id]').length >= 3",
                timeout=10000,
            )
            # La fila índice 1 (segunda más reciente) es la de Riesgo -> abrir modal de detalle, verificar 12 datos y guardar monto real ($24,000 -> <=50K)
            second_row_detail_btn = page.locator("#history-tbody tr[data-id]").nth(1).locator("button[data-action='open-detail']")
            second_row_detail_btn.click()
            page.wait_for_selector("#prediction-detail-modal:not(.hidden)", timeout=5000)
            assert page.locator("#detail-features-grid .detail-feature-item").count() == 12
            page.fill("#modal-actual-usd-input", "24000")
            page.click("#btn-modal-save-usd")
            page.wait_for_function(
                "() => (document.querySelector('#detail-real-result')?.textContent || '').includes('24')",
                timeout=8000,
            )
            page.screenshot(path=str(SCREENSHOTS_DIR / "3b_modal_expediente_12_datos.png"), full_page=True)
            page.click("#btn-close-detail-modal")
            page.wait_for_selector("#prediction-detail-modal", state="hidden", timeout=5000)
            page.wait_for_function(
                "() => document.querySelectorAll('#history-tbody tr[data-actual=\"<=50K\"]').length >= 1",
                timeout=8000,
            )
            print("[5/8] 3 Predicciones IA creadas (2 validadas a mano con REAL, 1 dejada pendiente en Historial).")
            page.screenshot(path=str(SCREENSHOTS_DIR / "3_historial_ia_vs_real.png"), full_page=True)

            # 6. Volver a Reentrenamiento, verificar contadores (5122 entrenables, 1 excluida) y entrenar desde BD
            page.click("button[data-tab='retrain']")
            page.wait_for_function(
                "() => document.querySelector('#stat-trainable-records')?.textContent?.replace(/[.,\\s]/g, '') === '5122'",
                timeout=10000,
            )
            human_val_ui = normalize_num_str(page.locator("#stat-human-validated").inner_text())
            pending_txt = page.locator("#stat-pending-hint").inner_text()
            assert human_val_ui == "2", f"Esperado 2 validadas a mano, obtenido {human_val_ui}"
            assert "1" in pending_txt, f"Esperado 1 pendiente excluida en '{pending_txt}'"

            page.click("#btn-start-retrain")
            page.wait_for_function(
                "() => (document.querySelector('#ws-status-badge')?.textContent || '').trim() === 'Completado'",
                timeout=60000,
            )
            ws_text = page.locator("#ws-terminal").inner_text()
            assert "5122 filas reales" in ws_text, f"No aparece conteo 5122 en terminal WS: {ws_text}"
            print("[6/8] Entrenamiento desde BD completado vía WebSocket con exactamente 5122 filas reales.")
            page.screenshot(path=str(SCREENSHOTS_DIR / "4_retrain_completado_ws.png"), full_page=True)

            # 7. Ir a Métricas SIN F5 y verificar que TODOS los KPIs y la matriz cambiaron en tiempo real
            page.click("button[data-tab='metrics']")
            page.wait_for_function(
                "() => { const v = document.querySelector('#cm-model-tag')?.textContent?.trim(); return v && v !== 'v20261117002816' && v !== 'v_latest'; }",
                timeout=10000,
            )
            new_ver = (page.locator("#cm-model-tag").text_content() or "").strip()
            new_mcc = page.locator("#kpi-mcc").inner_text().strip()
            new_thresh = page.locator("#kpi-threshold").inner_text().strip()
            new_cm_title = page.locator("#cm-eval-title").inner_text().strip()
            print(f"[7/8] Métricas NUEVO modelo en tiempo real -> version={new_ver}, MCC={new_mcc}, θ={new_thresh}, title='{new_cm_title}'")
            assert new_ver != init_ver
            assert new_mcc != init_mcc, "El MCC quedó estancado con el modelo anterior!"
            assert new_thresh != init_thresh, "El umbral quedó estancado con el modelo anterior!"
            assert new_cm_title != init_cm_title, "El total de clientes evaluados quedó estancado!"
            page.screenshot(path=str(SCREENSHOTS_DIR / "5_metrics_nuevo_modelo.png"), full_page=True)

            # 8. Alternar modelos EN VIVO (volver al modelo base v20261117002816 con botón de tabla, luego volver al nuevo con el selector)
            activate_old_btn = page.locator("button[data-action='activate-model'][data-version='v20261117002816']")
            activate_old_btn.wait_for(state="visible", timeout=8000)
            activate_old_btn.click()

            page.wait_for_function(
                "() => document.querySelector('#cm-model-tag')?.textContent?.trim() === 'v20261117002816'",
                timeout=10000,
            )
            sw_old_mcc = page.locator("#kpi-mcc").inner_text().strip()
            sw_old_thresh = page.locator("#kpi-threshold").inner_text().strip()
            print(f"[8a/8] Hot-Swap a v20261117002816 -> MCC={sw_old_mcc}, θ={sw_old_thresh}")
            assert sw_old_mcc == init_mcc == "0.6192"
            assert sw_old_thresh == init_thresh == "77.0%"

            # Ahora alternar de vuelta al nuevo modelo usando el desplegable + botón "Activar Versión"
            page.select_option("#model-version-selector", new_ver)
            page.click("#btn-activate-selected-model")
            page.wait_for_function(
                f"() => document.querySelector('#cm-model-tag')?.textContent?.trim() === '{new_ver}'",
                timeout=10000,
            )
            sw_new_mcc = page.locator("#kpi-mcc").inner_text().strip()
            sw_new_thresh = page.locator("#kpi-threshold").inner_text().strip()
            print(f"[8b/8] Hot-Swap de vuelta a {new_ver} -> MCC={sw_new_mcc}, θ={sw_new_thresh}")
            assert sw_new_mcc == new_mcc
            assert sw_new_thresh == new_thresh
            page.screenshot(path=str(SCREENSHOTS_DIR / "6_metrics_alternado_en_vivo.png"), full_page=True)

            browser.close()

        # Verificar 0 archivos en data/ y 0 errores JS
        data_files_after = sorted(p.name for p in DATA_DIR.iterdir())
        assert data_files_before == data_files_after, f"Archivos inesperados creados en data/: {data_files_after}"
        assert len(page_errors) == 0, f"Errores de página JS detectados: {page_errors}"
        assert len(console_errors) == 0, f"Errores de consola JS detectados: {console_errors}"
        print("\n=== PLAYWRIGHT E2E 100% EXITOSO: 0 ERRORES JS, 0 ARCHIVOS EN DISCO, HOT-SWAP EN TIEMPO REAL VERIFICADO ===")

    except Exception:
        print("DEBUG console_errors:", console_errors)
        print("DEBUG page_errors:", page_errors)
        try:
            print("DEBUG badge:", page.locator("#predict-actual-badge").text_content())
            print("DEBUG title:", page.locator("#decision-title").text_content())
            print("DEBUG toasts:", page.locator("#toast-container").text_content())
        except Exception:
            pass
        backend_proc.terminate()
        try:
            backend_proc.wait(timeout=3)
        except Exception:
            pass
        backend_log_file.flush()
        if backend_log_path.exists():
            lines = backend_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            print("DEBUG backend tail:\n", "\n".join(lines[-25:]))
        raise
    finally:
        frontend_httpd.shutdown()
        frontend_httpd.server_close()
        backend_proc.terminate()
        try:
            backend_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            backend_proc.kill()
        try:
            backend_log_file.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_playwright_e2e()
