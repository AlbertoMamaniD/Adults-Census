/**
 * RETRAINCENTER.JS — Módulo 4: Ingesta CSV a BD y Reentrenamiento Continuo MLOps
 * - Cero archivos CSV para entrenar: cada fila válida nueva se almacena en la tabla `predictions`.
 * - Validación fila por fila con reporte exacto de: enviadas, cargadas, duplicadas e inválidas.
 * - Reentrenamiento EXCLUSIVO desde la BD usando filas con resultado REAL (CSV + validadas a mano).
 */

import { apiService } from '../services/apiService.js';
import { stateService } from '../services/stateService.js';
import { loadMetricsData } from './metricsDashboard.js';
import { loadHistory } from './historyTable.js';

export function renderRetrainCenter(containerId) {
  const container = document.getElementById(containerId);
  if (!container) return;

  container.innerHTML = `
    <!-- Banner de Negocio MLOps -->
    <div class="bank-callout">
      <div class="bank-callout-icon" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
        </svg>
      </div>
      <div class="bank-callout-text">
        <h4>Ingesta Directa en Base de Datos y Reentrenamiento Validado (CRISP-ML(Q))</h4>
        <p>
          El sistema <strong>no entrena desde archivos en disco</strong>. Cada CSV cargado se valida <strong>fila por fila</strong> contra la base de datos (descartando duplicados y filas inválidas) e inserta solo registros nuevos en <code>predictions</code>. El reentrenamiento utiliza <strong>exclusivamente registros con resultado REAL confirmado</strong> (cargas CSV + predicciones validadas manualmente por un humano), excluyendo predicciones no validadas de la IA.
        </p>
      </div>
    </div>

    <div style="display: grid; grid-template-columns: 1fr; gap: 2rem;">
      <section class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
              Centro de Datos en BD y Reentrenamiento MLOps
            </h2>
            <p class="card-subtitle" style="margin: 0;">Ingesta incremental fila por fila a Supabase PostgreSQL y entrenamiento solo con ground truth humano.</p>
          </div>
          <button type="button" id="btn-refresh-db-stats" class="btn btn-secondary btn-sm">
            Actualizar Contadores BD
          </button>
        </div>

        <!-- Alerta de Autenticación si no hay token -->
        <div id="retrain-auth-alert" class="hidden" style="background-color: var(--color-warning-bg); border: 1px solid var(--color-warning-border); padding: 1rem; border-radius: var(--radius-md); margin-bottom: 1.5rem; display: flex; justify-content: space-between; align-items: center;">
          <div style="display: flex; align-items: center; gap: 0.75rem; color: var(--color-warning-hover); font-size: var(--font-size-sm);">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>
            <span><strong>Control de Seguridad Bancaria:</strong> Se requiere autorización de analista con token JWT para cargar lotes a la BD o iniciar el reentrenamiento.</span>
          </div>
          <button type="button" id="btn-login-retrain" class="btn btn-secondary btn-sm">Iniciar Sesión</button>
        </div>

        <!-- Resumen en Vivo de la Tabla predictions en BD -->
        <div class="db-stats-grid" id="db-stats-grid">
          <div class="db-stat-card">
            <span class="db-stat-label">Total Filas en BD</span>
            <div class="db-stat-value" id="stat-total-records">--</div>
            <span class="db-stat-hint">Registros totales en tabla predictions</span>
          </div>
          <div class="db-stat-card">
            <span class="db-stat-label">Cargas CSV (REAL)</span>
            <div class="db-stat-value" id="stat-csv-records">--</div>
            <span class="db-stat-hint">IA = NULL • REAL = poblado desde CSV</span>
          </div>
          <div class="db-stat-card">
            <span class="db-stat-label">Predicciones Validadas a Mano</span>
            <div class="db-stat-value" id="stat-human-validated">--</div>
            <span class="db-stat-hint" id="stat-pending-hint">Pendientes de validar (excluidas): --</span>
          </div>
          <div class="db-stat-card highlight">
            <span class="db-stat-label">Listas para Entrenar (REAL)</span>
            <div class="db-stat-value" id="stat-trainable-records">--</div>
            <span class="db-stat-hint" id="stat-class-split">&gt;50K: -- • &lt;=50K: --</span>
          </div>
        </div>

        <div style="display: grid; grid-template-columns: 1fr; gap: 1.5rem;">
          <!-- 1. Zona Drag & Drop para Cargar CSV hacia la Base de Datos -->
          <div>
            <label class="form-label">
              1. Carga Incremental de Lote (.CSV) hacia la Base de Datos
              <span class="badge badge-neutral">Validación Fila por Fila • Sin Archivos en Disco</span>
            </label>
            <div id="csv-dropzone" class="dropzone">
              <div class="dropzone-icon">
                <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" style="color: var(--color-accent-600);">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                  <polyline points="17 8 12 3 7 8"></polyline>
                  <line x1="12" y1="3" x2="12" y2="15"></line>
                </svg>
              </div>
              <p style="font-weight: var(--font-weight-semibold); margin-bottom: 0.25rem; color: var(--color-primary-800);">
                Arrastre y suelte su archivo CSV aquí, o <span style="color: var(--color-accent-600); text-decoration: underline;">seleccione desde su equipo</span>
              </p>
              <p style="font-size: var(--font-size-micro); color: var(--color-primary-500); margin: 0 auto; max-width: 34rem;">
                El sistema revisa fila por fila contra la BD: las filas inválidas y duplicadas se contabilizan sin cargarse; solo las filas nuevas y válidas se insertan en <code>predictions</code> con resultado REAL.
              </p>
              <input type="file" id="csv-file-input" accept=".csv" class="hidden" />
            </div>
            <div id="upload-status" style="margin-top: 0.75rem; font-size: var(--font-size-sm);" class="hidden"></div>
          </div>

          <!-- 2. Botón de Disparo de Re-entrenamiento desde la Base de Datos -->
          <div style="display: flex; justify-content: space-between; align-items: center; padding-top: 1.25rem; border-top: 1px solid var(--color-primary-200); flex-wrap: wrap; gap: 1rem;">
            <div>
              <strong style="color: var(--color-primary-900); font-size: var(--font-size-sm); display: block; margin-bottom: 0.2rem;">
                2. Entrenar / Reentrenar Modelo desde la Base de Datos:
              </strong>
              <p style="font-size: var(--font-size-micro); color: var(--color-primary-500); margin: 0; max-width: 36rem;">
                Lee únicamente los registros con columna <strong>REAL</strong> confirmada (CSV + predicciones validadas a mano), calibra el umbral óptimo contra el costo 3:1 y despliega la nueva versión en vivo.
              </p>
            </div>
            <button type="button" id="btn-start-retrain" class="btn btn-primary" style="min-width: 15rem;">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>
              Entrenar desde Base de Datos
            </button>
          </div>
        </div>

        <!-- 3. Terminal de Streaming en Vivo (WebSocket) -->
        <div style="margin-top: 2rem;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.5rem;">
            <label class="form-label" style="margin: 0; font-weight: 600;">
              Consola de Trazabilidad en Vivo (WebSocket Event Stream)
            </label>
            <span class="badge badge-neutral" id="ws-status-badge">WebSocket Inactivo</span>
          </div>

          <div class="progress-bar-container" style="height: 0.5rem; margin-bottom: 0.75rem;">
            <div id="retrain-progress-bar" class="progress-bar-fill" style="width: 0%;"></div>
          </div>

          <div id="ws-terminal" class="log-stream-terminal">
            <div style="color: #64748b;">[SISTEMA BANCARIO] Esperando carga de lote o inicio de entrenamiento desde Base de Datos...</div>
          </div>
        </div>
      </section>
    </div>
  `;

  setupRetrainEvents(container);
  loadTrainingStats(container);
}

export async function loadTrainingStats(container) {
  if (!container) return;
  const authAlert = container.querySelector('#retrain-auth-alert');
  const elTotal = container.querySelector('#stat-total-records');
  const elCsv = container.querySelector('#stat-csv-records');
  const elHuman = container.querySelector('#stat-human-validated');
  const elPendingHint = container.querySelector('#stat-pending-hint');
  const elTrainable = container.querySelector('#stat-trainable-records');
  const elClassSplit = container.querySelector('#stat-class-split');

  if (!apiService.isAuthenticated()) {
    authAlert?.classList.remove('hidden');
    if (elTotal) elTotal.textContent = '--';
    if (elCsv) elCsv.textContent = '--';
    if (elHuman) elHuman.textContent = '--';
    if (elPendingHint) elPendingHint.textContent = 'Inicie sesión para consultar la BD';
    if (elTrainable) elTrainable.textContent = '--';
    if (elClassSplit) elClassSplit.textContent = '>50K: -- • <=50K: --';
    return;
  }

  authAlert?.classList.add('hidden');

  try {
    const stats = await apiService.getTrainingStats();
    if (elTotal) elTotal.textContent = Number(stats.total_records || 0).toLocaleString();
    if (elCsv) elCsv.textContent = Number(stats.csv_records || 0).toLocaleString();
    if (elHuman) elHuman.textContent = Number(stats.human_validated_predictions || 0).toLocaleString();
    if (elPendingHint) {
      elPendingHint.textContent = `Pendientes sin validar (excluidas): ${Number(stats.pending_validation_predictions || 0).toLocaleString()}`;
    }
    if (elTrainable) elTrainable.textContent = Number(stats.trainable_records || 0).toLocaleString();
    if (elClassSplit) {
      elClassSplit.textContent = `>50K: ${Number(stats.trainable_positive || 0).toLocaleString()} • <=50K: ${Number(stats.trainable_negative || 0).toLocaleString()}`;
    }
  } catch (err) {
    console.warn('[RetrainCenter] No se pudieron cargar estadísticas de BD:', err);
  }
}

function setupRetrainEvents(container) {
  const dropzone = container.querySelector('#csv-dropzone');
  const fileInput = container.querySelector('#csv-file-input');
  const uploadStatus = container.querySelector('#upload-status');
  const btnStartRetrain = container.querySelector('#btn-start-retrain');
  const btnRefreshStats = container.querySelector('#btn-refresh-db-stats');
  const terminal = container.querySelector('#ws-terminal');
  const progressBar = container.querySelector('#retrain-progress-bar');
  const wsBadge = container.querySelector('#ws-status-badge');
  const authAlert = container.querySelector('#retrain-auth-alert');
  const btnLoginRetrain = container.querySelector('#btn-login-retrain');

  btnLoginRetrain?.addEventListener('click', () => window.openLoginModal?.());
  btnRefreshStats?.addEventListener('click', () => loadTrainingStats(container));

  // Verificar estado de autenticación
  if (!apiService.isAuthenticated()) {
    authAlert.classList.remove('hidden');
  }

  // Escuchar evento global de logout
  if (typeof window !== 'undefined' && !container.__hasLogoutListener) {
    window.addEventListener('auth:logout', () => {
      authAlert.classList.remove('hidden');
      loadTrainingStats(container);
    });
    container.__hasLogoutListener = true;
  }

  let currentUploadedDatasetId = null;
  let pendingUploads = 0;
  let isRetraining = false;
  const originalRetrainBtnHtml = btnStartRetrain?.innerHTML || '';

  function syncRetrainControlState() {
    if (!btnStartRetrain) return;
    if (pendingUploads > 0) {
      btnStartRetrain.disabled = true;
      btnStartRetrain.innerHTML = '<span class="spinner" aria-hidden="true"></span> Esperando fin de carga CSV...';
    } else if (isRetraining) {
      btnStartRetrain.disabled = true;
    } else {
      btnStartRetrain.disabled = false;
      btnStartRetrain.innerHTML = originalRetrainBtnHtml;
    }
  }

  async function runManagedUpload(file) {
    pendingUploads += 1;
    syncRetrainControlState();
    try {
      await handleFileUpload(file, uploadStatus, container, (id) => {
        currentUploadedDatasetId = id;
      });
    } finally {
      pendingUploads = Math.max(0, pendingUploads - 1);
      syncRetrainControlState();
    }
  }

  // Eventos de Dropzone
  dropzone.addEventListener('click', () => fileInput.click());

  dropzone.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropzone.classList.add('dragover');
  });

  dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));

  dropzone.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone.classList.remove('dragover');
    if (e.dataTransfer.files.length > 0) {
      runManagedUpload(e.dataTransfer.files[0]);
    }
  });

  fileInput.addEventListener('change', (e) => {
    if (e.target.files.length > 0) {
      runManagedUpload(e.target.files[0]);
      fileInput.value = '';
    }
  });

  // Botón Reentrenar desde BD
  btnStartRetrain.addEventListener('click', async () => {
    if (pendingUploads > 0) {
      window.showToast?.('Espere a que termine la carga del CSV en curso antes de entrenar.', 'warning');
      return;
    }
    if (!apiService.isAuthenticated()) {
      window.showToast?.('Se requiere autenticación para reentrenar el modelo.', 'error');
      window.openLoginModal?.();
      return;
    }

    isRetraining = true;
    syncRetrainControlState();
    terminal.innerHTML = '';
    const initLine = document.createElement('div');
    initLine.style.color = '#38bdf8';
    initLine.textContent = '[INICIO] Conectando WebSocket y consultando registros con resultado REAL en Base de Datos...';
    terminal.appendChild(initLine);
    progressBar.style.width = '5%';
    wsBadge.textContent = 'Conectando...';
    wsBadge.className = 'badge badge-warning';

    apiService.connectWebSocket(
      (data) => {
        wsBadge.textContent = 'En Ejecución';
        wsBadge.className = 'badge badge-positive';

        const stage = data.stage || 'proceso';
        const msg = String(data.message || (typeof data === 'object' ? JSON.stringify(data) : data));
        const progress = data.progress !== undefined ? Number(data.progress) : (data.progress_pct !== undefined ? Number(data.progress_pct) : 0);

        if (!isNaN(progress) && progress > 0) {
          progressBar.style.width = `${Math.min(100, Math.max(0, progress))}%`;
        }

        const logLine = document.createElement('div');
        logLine.style.marginBottom = '0.25rem';

        if (stage === 'completed') {
          logLine.style.color = '#34d399';
          const strongTag = document.createElement('strong');
          strongTag.textContent = '[EXITO] ';
          logLine.appendChild(strongTag);
          logLine.appendChild(document.createTextNode(msg));

          progressBar.style.width = '100%';
          wsBadge.textContent = 'Completado';
          wsBadge.className = 'badge badge-positive';
          currentUploadedDatasetId = null;

          const payload = data.payload || {};
          if (payload.new_model_version) {
            stateService.setSystemStatus(true, payload.new_model_version, payload.threshold);
          }

          const metricsPane = document.getElementById('tab-metrics');
          if (metricsPane) loadMetricsData(metricsPane, true);

          const histPane = document.getElementById('tab-history');
          if (histPane) loadHistory(histPane, 15, 0, true);

          loadTrainingStats(container);
          window.showToast?.('Entrenamiento desde BD completado y modelo activado en vivo.', 'success');
        } else if (stage === 'model_switched') {
          logLine.style.color = '#38bdf8';
          const strongTag = document.createElement('strong');
          strongTag.textContent = '[MODELO ALTERNADO] ';
          logLine.appendChild(strongTag);
          logLine.appendChild(document.createTextNode(msg));

          const payload = data.payload || {};
          if (payload.new_model_version) {
            stateService.setSystemStatus(true, payload.new_model_version, payload.threshold);
          }
          const metricsPane = document.getElementById('tab-metrics');
          if (metricsPane) loadMetricsData(metricsPane, true);
        } else if (stage === 'rejected' || stage === 'superseded') {
          logLine.style.color = '#fbbf24';
          const strongTag = document.createElement('strong');
          strongTag.textContent = `[${stage.toUpperCase()}] `;
          logLine.appendChild(strongTag);
          logLine.appendChild(document.createTextNode(msg));

          progressBar.style.width = '100%';
          wsBadge.textContent = stage === 'rejected' ? 'Rechazado (Calidad)' : 'Superado';
          wsBadge.className = 'badge badge-warning';
          window.showToast?.(msg, 'warning');
        } else if (stage === 'error') {
          logLine.style.color = '#f87171';
          const strongTag = document.createElement('strong');
          strongTag.textContent = '[ERROR] ';
          logLine.appendChild(strongTag);
          logLine.appendChild(document.createTextNode(msg));

          wsBadge.textContent = 'Error';
          wsBadge.className = 'badge badge-negative';
          window.showToast?.(`Fallo en entrenamiento: ${msg}`, 'error');
        } else {
          const stageSpan = document.createElement('span');
          stageSpan.style.color = '#94a3b8';
          stageSpan.textContent = `[${stage.toUpperCase()}] `;
          logLine.appendChild(stageSpan);
          logLine.appendChild(document.createTextNode(msg));
        }

        terminal.appendChild(logLine);
        terminal.scrollTop = terminal.scrollHeight;
      },
      () => {
        wsBadge.textContent = 'Error WS';
        wsBadge.className = 'badge badge-negative';
      },
      () => {
        if (wsBadge.textContent !== 'Completado' && wsBadge.textContent !== 'Error' && wsBadge.textContent !== 'Rechazado (Calidad)') {
          wsBadge.textContent = 'Canal Cerrado';
          wsBadge.className = 'badge badge-neutral';
        }
      }
    );

    try {
      const retrainResp = await apiService.triggerRetrain(currentUploadedDatasetId);
      if (retrainResp && retrainResp.new_model_version) {
        stateService.setSystemStatus(true, retrainResp.new_model_version, retrainResp.threshold);
        const metricsPane = document.getElementById('tab-metrics');
        if (metricsPane) loadMetricsData(metricsPane, true);
      }
      loadTrainingStats(container);
    } catch (err) {
      const errLine = document.createElement('div');
      errLine.style.color = '#f87171';
      errLine.textContent = `[ERROR DE DISPARO] ${err.message}`;
      terminal.appendChild(errLine);
      wsBadge.textContent = 'Error';
      wsBadge.className = 'badge badge-negative';
      window.showToast?.(`Error al entrenar: ${err.message}`, 'error');
    } finally {
      isRetraining = false;
      syncRetrainControlState();
    }
  });
}

async function handleFileUpload(file, statusEl, container, onDatasetUploaded = null) {
  if (!apiService.isAuthenticated()) {
    window.showToast?.('Inicie sesión para cargar lotes CSV a la base de datos.', 'error');
    window.openLoginModal?.();
    return;
  }

  if (!file || !file.name || !file.name.toLowerCase().endsWith('.csv')) {
    statusEl.innerHTML = `<div class="badge badge-negative">El archivo debe tener formato .csv</div>`;
    statusEl.classList.remove('hidden');
    return;
  }

  statusEl.innerHTML = `<div style="color: var(--color-primary-600);"><span class="spinner"></span> Revisando fila por fila y comparando contra la Base de Datos (${(file.size / (1024 * 1024)).toFixed(2)} MB)...</div>`;
  statusEl.classList.remove('hidden');

  try {
    const res = await apiService.uploadDataset(file);
    if (onDatasetUploaded && res.dataset_id) {
      onDatasetUploaded(res.dataset_id);
    }

    const totalRows = Number(res.total_rows ?? res.rows_ingested ?? 0);
    const insertedRows = Number(res.inserted_rows ?? res.rows_ingested ?? 0);
    const duplicateRows = Number(res.duplicate_rows ?? 0);
    const invalidRows = Number(res.invalid_rows ?? 0);
    const totalDbRows = Number(res.total_db_rows ?? 0);
    const trainableDbRows = Number(res.trainable_db_rows ?? 0);
    const sampleErrors = Array.isArray(res.sample_errors) ? res.sample_errors : [];

    statusEl.innerHTML = '';
    const report = document.createElement('div');
    report.className = 'ingestion-report';

    const titleEl = document.createElement('div');
    titleEl.className = 'ingestion-report-title';
    titleEl.textContent = `Resultado de Carga en Base de Datos — ${res.filename || file.name} (Lote #${res.dataset_id || 1})`;
    report.appendChild(titleEl);

    const summaryEl = document.createElement('div');
    summaryEl.className = 'ingestion-report-summary';
    summaryEl.textContent = res.message || `Se enviaron ${totalRows} filas: ${insertedRows} cargadas, ${duplicateRows} duplicadas, ${invalidRows} inválidas.`;
    report.appendChild(summaryEl);

    const kpiGrid = document.createElement('div');
    kpiGrid.className = 'ingestion-kpi-grid';

    const pills = [
      { cls: '', num: totalRows, txt: 'Enviadas' },
      { cls: 'inserted', num: insertedRows, txt: 'Cargadas (Nuevas)' },
      { cls: 'duplicate', num: duplicateRows, txt: 'Duplicadas' },
      { cls: 'invalid', num: invalidRows, txt: 'Inválidas' },
    ];
    pills.forEach(({ cls, num, txt }) => {
      const pill = document.createElement('div');
      pill.className = `ingestion-kpi-pill ${cls}`.trim();
      const nEl = document.createElement('span');
      nEl.className = 'ingestion-kpi-num';
      nEl.textContent = num.toLocaleString();
      const tEl = document.createElement('span');
      tEl.className = 'ingestion-kpi-txt';
      tEl.textContent = txt;
      pill.appendChild(nEl);
      pill.appendChild(tEl);
      kpiGrid.appendChild(pill);
    });
    report.appendChild(kpiGrid);

    const dbSummary = document.createElement('div');
    dbSummary.style.fontSize = '0.8125rem';
    dbSummary.style.color = 'var(--color-primary-700)';
    dbSummary.textContent = `Estado actual de la BD: ${totalDbRows.toLocaleString()} filas totales en predictions (${trainableDbRows.toLocaleString()} con resultado REAL listas para entrenamiento).`;
    report.appendChild(dbSummary);

    if (sampleErrors.length > 0) {
      const details = document.createElement('details');
      details.className = 'ingestion-errors-details';
      const summary = document.createElement('summary');
      summary.textContent = `Ver detalle de filas inválidas (primeras ${sampleErrors.length} de ${invalidRows})`;
      details.appendChild(summary);
      const ul = document.createElement('ul');
      sampleErrors.forEach((errTxt) => {
        const li = document.createElement('li');
        li.textContent = errTxt;
        ul.appendChild(li);
      });
      details.appendChild(ul);
      report.appendChild(details);
    }

    statusEl.appendChild(report);

    // Actualizar contadores BD e historial
    await loadTrainingStats(container);
    const histPane = document.getElementById('tab-history');
    if (histPane) loadHistory(histPane, 15, 0, true);

    window.showToast?.(
      `Carga procesada: ${insertedRows} nuevas, ${duplicateRows} duplicadas, ${invalidRows} inválidas.`,
      insertedRows > 0 ? 'success' : 'warning'
    );
  } catch (err) {
    statusEl.innerHTML = '';
    const errBox = document.createElement('div');
    errBox.style.cssText = 'background-color: var(--color-negative-bg); border: 1px solid var(--color-negative-border); color: var(--color-negative); padding: 0.75rem; border-radius: var(--radius-sm); display: flex; align-items: center; gap: 0.5rem;';
    errBox.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>';
    const textSpan = document.createElement('span');
    const strongPrefix = document.createElement('strong');
    strongPrefix.textContent = 'Error en la Ingesta: ';
    textSpan.appendChild(strongPrefix);
    textSpan.appendChild(document.createTextNode(err.message || 'Error desconocido'));
    errBox.appendChild(textSpan);
    statusEl.appendChild(errBox);
    window.showToast?.(`Error al subir CSV: ${err.message}`, 'error');
  }
}
