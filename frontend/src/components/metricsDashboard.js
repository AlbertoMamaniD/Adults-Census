/**
 * METRICSDASHBOARD.JS — Módulo 2: Panel Ejecutivo de Métricas de Riesgo y Gestor de Versiones MLOps
 * - Traduce métricas ML a indicadores bancarios 100% dinámicos (cero valores estancados).
 * - Permite alternar entre versiones entrenadas en tiempo real (Hot-Swap Zero-Downtime).
 */

import { apiService } from '../services/apiService.js';
import { stateService } from '../services/stateService.js';

let activeMetricsRequestId = 0;
let activeModelsRequestId = 0;

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

export function renderMetricsDashboard(containerId) {
  const container = document.getElementById(containerId);
  if (!container) return;

  container.innerHTML = `
    <!-- Banner de Negocio para el Comité de Crédito y Auditoría -->
    <div class="bank-callout">
      <div class="bank-callout-icon" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="18" y1="20" x2="18" y2="10"></line>
          <line x1="12" y1="20" x2="12" y2="4"></line>
          <line x1="6" y1="20" x2="6" y2="14"></line>
        </svg>
      </div>
      <div class="bank-callout-text">
        <h4>Panel Ejecutivo de Rendimiento y Versionado de Modelos en Tiempo Real</h4>
        <p id="metrics-banner-summary">
          Este panel expone en tiempo real el comportamiento del modelo activo en memoria sobre su muestra independiente de validación. Todas las métricas están calibradas bajo la directiva de <strong>minimizar la mora bancaria</strong> (FP = 3x vs FN = 1x) y se actualizan al instante al reentrenar o alternar entre versiones.
        </p>
      </div>
    </div>

    <div>
      <div class="card-header" style="margin-bottom: 1.25rem; padding-bottom: 0.75rem; gap: 1rem; flex-wrap: wrap;">
        <div style="min-width: 0; flex: 1 1 18rem;">
          <h2>Indicadores Clave de Desempeño (KPIs)</h2>
          <p class="text-muted" style="font-size: var(--font-size-sm); margin: 0;">
            Evaluación en vivo del modelo <strong id="metrics-active-version-inline">--</strong> bajo CRISP-ML(Q).
          </p>
        </div>
        <div class="model-switcher-bar">
          <select id="model-version-selector" class="history-filter-select" aria-label="Seleccionar versión de modelo para activar">
            <option value="">Cargando versiones...</option>
          </select>
          <button type="button" id="btn-activate-selected-model" class="btn btn-primary btn-sm">
            Activar Versión
          </button>
          <button type="button" id="btn-refresh-metrics" class="btn btn-secondary btn-sm">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
            Actualizar
          </button>
        </div>
      </div>

      <!-- Grid de KPIs Clave Traducidos a Negocio -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">Confiabilidad Global (MCC)</div>
          <div class="kpi-value" id="kpi-mcc">--</div>
          <div class="kpi-goal" id="kpi-mcc-goal">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>
            Meta Regulatoria: MCC ≥ 0.55
          </div>
          <div class="kpi-subtext" id="kpi-mcc-subtext">
            Mide el balance real en carteras desbalanceadas considerando las 4 celdas de la matriz.
          </div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">Poder Separador (ROC-AUC)</div>
          <div class="kpi-value" id="kpi-roc-auc">--</div>
          <div class="kpi-goal" id="kpi-roc-goal">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>
            Meta: ROC-AUC ≥ 0.85
          </div>
          <div class="kpi-subtext" id="kpi-roc-subtext">
            Capacidad discriminativa del modelo activo para separar perfiles solventes de insolventes.
          </div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">Efectividad en Aprobados</div>
          <div class="kpi-value" id="kpi-precision">--</div>
          <div class="kpi-goal" id="kpi-precision-goal">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>
            Meta: Precisión ≥ 75%
          </div>
          <div class="kpi-subtext" id="kpi-precision-subtext">
            Porcentaje de clientes precalificados que realmente superan el umbral de $50K USD.
          </div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">Cobertura de Mercado (Recall)</div>
          <div class="kpi-value" id="kpi-recall">--</div>
          <div class="kpi-goal" id="kpi-recall-goal">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>
            Meta: Recall ≥ 60%
          </div>
          <div class="kpi-subtext" id="kpi-recall-subtext">
            Proporción del universo de clientes solventes detectados correctamente por el modelo activo.
          </div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">Filtro de Seguridad (θ)</div>
          <div class="kpi-value" id="kpi-threshold" style="color: var(--color-accent-600);">--</div>
          <div class="kpi-goal" id="kpi-threshold-goal" style="color: var(--color-accent-700);">
            Umbral Óptimo Calibrado
          </div>
          <div class="kpi-subtext" id="kpi-threshold-subtext">
            Calibrado matemáticamente para minimizar la mora y el riesgo financiero.
          </div>
        </div>
      </div>

      <!-- Detalle de Matriz de Confusión y Función de Costo -->
      <div class="confusion-matrix-wrapper">
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title" id="cm-eval-title">Matriz de Rendimiento Crediticio</h3>
              <p class="card-subtitle" style="margin: 0;" id="cm-eval-subtitle">Prueba independiente sobre el 20% de solicitudes no vistas durante el entrenamiento.</p>
            </div>
            <span class="badge badge-neutral" id="cm-model-tag">v_latest</span>
          </div>

          <div class="cm-grid">
            <div class="cm-cell tn">
              <div class="cm-value text-muted" id="cm-tn">--</div>
              <div class="cm-title">Verdaderos Negativos (TN)</div>
              <span id="cm-tn-desc" style="font-size: 0.75rem; color: var(--color-primary-600); display: block; margin-top: 0.25rem;">
                <strong>Capital Protegido:</strong> Calculando desglose de cartera...
              </span>
            </div>

            <div class="cm-cell fp">
              <div class="cm-value text-negative" id="cm-fp">--</div>
              <div class="cm-title text-negative">Falsos Positivos (FP)</div>
              <span id="cm-fp-desc" style="font-size: 0.75rem; color: var(--color-negative); display: block; margin-top: 0.25rem;">
                <strong>Riesgo Crítico de Mora (Costo 3x):</strong> Calculando exposición al riesgo...
              </span>
            </div>

            <div class="cm-cell fn">
              <div class="cm-value text-warning" id="cm-fn">--</div>
              <div class="cm-title text-warning">Falsos Negativos (FN)</div>
              <span id="cm-fn-desc" style="font-size: 0.75rem; color: var(--color-warning); display: block; margin-top: 0.25rem;">
                <strong>Costo de Oportunidad Comercial (Costo 1x):</strong> Calculando clientes desatendidos...
              </span>
            </div>

            <div class="cm-cell tp">
              <div class="cm-value text-positive" id="cm-tp">--</div>
              <div class="cm-title text-positive">Verdaderos Positivos (TP)</div>
              <span id="cm-tp-desc" style="font-size: 0.75rem; color: var(--color-positive); display: block; margin-top: 0.25rem;">
                <strong>Colocación Exitosa:</strong> Calculando colocación de créditos...
              </span>
            </div>
          </div>
        </section>

        <!-- Justificación de Negocio Bancario y Gestión de Pérdida Asimétrica -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">Política de Protección Patrimonial (Costo 3:1)</h3>
              <p class="card-subtitle" style="margin: 0;">¿Por qué no usamos el umbral convencional del 50%?</p>
            </div>
          </div>
          <div style="font-size: var(--font-size-sm); color: var(--color-primary-700); line-height: 1.6;">
            <p><strong>Fórmula de Penalización Financiera:</strong></p>
            <div style="background-color: var(--color-primary-50); border: 1px solid var(--color-primary-200); padding: 0.875rem 1rem; border-radius: var(--radius-sm); font-family: monospace; margin-bottom: 1rem;">
              Costo de Riesgo = 3 × FP + 1 × FN = <span id="cm-cost-val" style="font-weight: bold; color: var(--color-accent-700); font-size: 1rem;">--</span>
            </div>
            <p style="margin-bottom: 0.5rem;">
              • <strong>Falso Positivo (Ponderación 3x):</strong> Otorgar crédito a una persona insolvente compromete el capital del banco, genera provisiones por morosidad y altos costos judiciales de cobranza.
            </p>
            <p style="margin-bottom: 0.5rem;">
              • <strong>Falso Negativo (Ponderación 1x):</strong> No ofertar a un cliente solvente solo implica el costo de oportunidad de no ganar intereses, pero el patrimonio del banco no corre peligro.
            </p>
            <p id="cm-policy-threshold" style="margin-bottom: 0;">
              • <strong>Umbral Óptimo Calibrado:</strong> Minimizando el costo asimétrico 3×FP + 1×FN con alta efectividad asegurada.
            </p>
          </div>
        </section>
      </div>

      <!-- Registro Comparativo de Versiones de Modelos (Alternar en Tiempo Real) -->
      <section class="card" style="margin-top: 1.5rem;">
        <div class="card-header">
          <div>
            <h3 class="card-title">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="16 3 21 3 21 8"></polyline><line x1="4" y1="20" x2="21" y2="3"></line><polyline points="21 16 21 21 16 21"></polyline><line x1="15" y1="15" x2="21" y2="21"></line><line x1="4" y1="4" x2="9" y2="9"></line></svg>
              Versiones de Modelos Registradas (Alternar en Producción)
            </h3>
            <p class="card-subtitle" style="margin: 0;">Compare métricas entre iteraciones de entrenamiento y alterne el modelo activo con 1 clic sin reiniciar el servidor.</p>
          </div>
          <span class="badge badge-neutral" id="models-count-badge">0 versiones</span>
        </div>

        <div class="table-responsive">
          <table class="data-table compact" id="models-versions-table">
            <thead>
              <tr>
                <th>Versión</th>
                <th>Fecha Entrenamiento</th>
                <th>Filas BD</th>
                <th>MCC</th>
                <th>ROC-AUC</th>
                <th>Precisión</th>
                <th>Recall</th>
                <th>Umbral θ</th>
                <th>Estado</th>
                <th>Acción</th>
              </tr>
            </thead>
            <tbody id="models-versions-tbody">
              <tr>
                <td colspan="10" style="text-align: center; padding: 1.5rem; color: var(--color-primary-500);">
                  Cargando versiones de modelos...
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  `;

  const btnRefresh = container.querySelector('#btn-refresh-metrics');
  const selector = container.querySelector('#model-version-selector');
  const btnActivateSelected = container.querySelector('#btn-activate-selected-model');
  const modelsTbody = container.querySelector('#models-versions-tbody');

  btnRefresh.addEventListener('click', () => loadMetricsData(container));

  // Suscribirse a cambios de versión activa o pestaña evitando recargas repetitivas innecesarias
  let lastSeenModel = stateService.activeModel;
  let lastSeenTab = stateService.activeTab;

  async function handleModelActivation(targetVersion, triggerBtn = null) {
    if (!targetVersion) return;
    if (!apiService.isAuthenticated()) {
      window.showToast?.('Inicie sesión como analista para alternar entre versiones de modelos.', 'error');
      window.openLoginModal?.();
      return;
    }

    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const resp = await apiService.activateModel(targetVersion);
      lastSeenModel = resp.active_model_version;
      stateService.setSystemStatus(true, resp.active_model_version, resp.threshold);
      await loadMetricsData(container, true);
      window.showToast?.(resp.message || `Modelo ${targetVersion} activado en tiempo real.`, 'success');
    } catch (err) {
      window.showToast?.(`Error al alternar modelo: ${err.message}`, 'error');
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  btnActivateSelected?.addEventListener('click', () => {
    const val = selector?.value;
    if (val) handleModelActivation(val, btnActivateSelected);
  });

  modelsTbody?.addEventListener('click', (e) => {
    const btn = e.target.closest ? e.target.closest('button[data-action="activate-model"]') : null;
    if (!btn) return;
    const version = btn.getAttribute('data-version');
    if (version) handleModelActivation(version, btn);
  });

  stateService.subscribe((state) => {
    const modelChanged = Boolean(state.activeModel && state.activeModel !== lastSeenModel);
    const enteredMetrics = state.activeTab === 'metrics' && lastSeenTab !== 'metrics';
    lastSeenModel = state.activeModel;
    lastSeenTab = state.activeTab;
    if (modelChanged || enteredMetrics) {
      loadMetricsData(container, modelChanged);
    }
  });

  loadMetricsData(container);
}

export async function loadModelVersionsList(container) {
  if (!container) return;
  const tbody = container.querySelector('#models-versions-tbody');
  const selector = container.querySelector('#model-version-selector');
  const countBadge = container.querySelector('#models-count-badge');

  if (!tbody && !selector) return;

  const reqId = ++activeModelsRequestId;
  try {
    const versions = await apiService.getModels();
    if (reqId !== activeModelsRequestId || !Array.isArray(versions)) return;

    if (countBadge) {
      countBadge.textContent = `${versions.length} ${versions.length === 1 ? 'versión' : 'versiones'}`;
    }

    if (selector) {
      const activatable = versions.filter((v) => v.can_activate);
      const versionsSig = activatable.map((v) => `${v.model_version}:${v.is_serving}:${v.threshold}`).join('|');
      const prevSig = selector.dataset ? selector.dataset.renderedSig : selector.__renderedSig;
      if (prevSig !== versionsSig) {
        if (activatable.length === 0) {
          selector.innerHTML = '<option value="">Sin modelos disponibles</option>';
        } else {
          selector.innerHTML = activatable
            .map((v) => {
              const label = `${v.model_version} · MCC ${Number(v.metrics?.mcc ?? 0).toFixed(4)} · θ=${Number(v.threshold).toFixed(2)}${v.is_serving ? ' (ACTIVO)' : ''}`;
              return `<option value="${escapeHtml(v.model_version)}" ${v.is_serving ? 'selected' : ''}>${escapeHtml(label)}</option>`;
            })
            .join('');
        }
        if (selector.dataset) {
          selector.dataset.renderedSig = versionsSig;
        } else {
          selector.__renderedSig = versionsSig;
        }
      }
    }

    if (tbody) {
      if (versions.length === 0) {
        tbody.innerHTML = '<tr><td colspan="10" style="text-align: center; padding: 1.5rem; color: var(--color-primary-500);">No existen modelos registrados aún.</td></tr>';
        return;
      }

      tbody.innerHTML = versions
        .map((v) => {
          const m = v.metrics || {};
          const dateStr = v.trained_at ? new Date(v.trained_at).toLocaleString() : '--';
          const rowsTxt = m.training_rows_used ? Number(m.training_rows_used).toLocaleString() : 'Base';
          const statusBadge = v.is_serving
            ? '<span class="badge badge-positive">ACTIVO EN VIVO</span>'
            : v.can_activate
              ? '<span class="badge badge-neutral">Disponible</span>'
              : '<span class="badge badge-negative">Rechazado / Sin binario</span>';

          let actionHtml = '<span class="text-muted" style="font-size: 0.78rem;">No disponible</span>';
          if (v.is_serving) {
            actionHtml = '<button type="button" class="btn btn-secondary btn-sm" disabled>En Producción</button>';
          } else if (v.can_activate) {
            actionHtml = `<button type="button" class="btn btn-primary btn-sm" data-action="activate-model" data-version="${escapeHtml(v.model_version)}">Activar</button>`;
          }

          return `
            <tr class="model-version-row ${v.is_serving ? 'active-row' : ''}" data-model-version="${escapeHtml(v.model_version)}">
              <td><strong style="color: var(--color-primary-900);">${escapeHtml(v.model_version)}</strong></td>
              <td style="white-space: nowrap; font-size: 0.8125rem;">${escapeHtml(dateStr)}</td>
              <td style="font-size: 0.8125rem;">${escapeHtml(rowsTxt)}</td>
              <td><strong>${escapeHtml(Number(m.mcc ?? 0).toFixed(4))}</strong></td>
              <td>${escapeHtml(Number(m.roc_auc ?? 0).toFixed(4))}</td>
              <td>${escapeHtml((Number(m.precision ?? 0) * 100).toFixed(1))}%</td>
              <td>${escapeHtml((Number(m.recall ?? 0) * 100).toFixed(1))}%</td>
              <td><strong>${escapeHtml((Number(v.threshold ?? 0) * 100).toFixed(1))}%</strong></td>
              <td>${statusBadge}</td>
              <td>${actionHtml}</td>
            </tr>
          `;
        })
        .join('');
    }
  } catch (err) {
    console.warn('[METRICS] No se pudo cargar el listado de versiones:', err);
  }
}

export async function loadMetricsData(container, animateUpdate = false) {
  const reqId = ++activeMetricsRequestId;
  try {
    const data = await apiService.getMetrics();
    if (reqId !== activeMetricsRequestId) return;
    const metrics = data.metrics || {};
    const cm = metrics.confusion_matrix || {};

    const elMcc = container.querySelector('#kpi-mcc');
    const elRoc = container.querySelector('#kpi-roc-auc');
    const elPrec = container.querySelector('#kpi-precision');
    const elRecall = container.querySelector('#kpi-recall');
    const elThresh = container.querySelector('#kpi-threshold');

    const elTn = container.querySelector('#cm-tn');
    const elFp = container.querySelector('#cm-fp');
    const elFn = container.querySelector('#cm-fn');
    const elTp = container.querySelector('#cm-tp');
    const elCost = container.querySelector('#cm-cost-val');
    const elTag = container.querySelector('#cm-model-tag');
    const elVersionInline = container.querySelector('#metrics-active-version-inline');
    const elBannerSummary = container.querySelector('#metrics-banner-summary');

    const elThreshGoal = container.querySelector('#kpi-threshold-goal');
    const elThreshSubtext = container.querySelector('#kpi-threshold-subtext');
    const elPolicyThresh = container.querySelector('#cm-policy-threshold');
    const elTnDesc = container.querySelector('#cm-tn-desc');
    const elFpDesc = container.querySelector('#cm-fp-desc');
    const elFnDesc = container.querySelector('#cm-fn-desc');
    const elTpDesc = container.querySelector('#cm-tp-desc');
    const elRocSub = container.querySelector('#kpi-roc-subtext');
    const elPrecSub = container.querySelector('#kpi-precision-subtext');
    const elRecallSub = container.querySelector('#kpi-recall-subtext');
    const elCmSubtitle = container.querySelector('#cm-eval-subtitle');

    const threshPct = (data.threshold !== null && data.threshold !== undefined) ? (Number(data.threshold) * 100).toFixed(1) : '--';
    const threshVal = (data.threshold !== null && data.threshold !== undefined) ? Number(data.threshold).toFixed(2) : '--';

    const mccNum = (metrics.mcc !== null && metrics.mcc !== undefined) ? Number(metrics.mcc) : null;
    const rocNum = (metrics.roc_auc !== null && metrics.roc_auc !== undefined) ? Number(metrics.roc_auc) : null;
    const precNum = (metrics.precision !== null && metrics.precision !== undefined) ? Number(metrics.precision) : null;
    const recNum = (metrics.recall !== null && metrics.recall !== undefined) ? Number(metrics.recall) : null;

    if (elMcc) elMcc.textContent = mccNum !== null ? mccNum.toFixed(4) : '--';
    if (elRoc) elRoc.textContent = rocNum !== null ? rocNum.toFixed(4) : '--';
    if (elPrec) elPrec.textContent = precNum !== null ? `${(precNum * 100).toFixed(1)}%` : '--';
    if (elRecall) elRecall.textContent = recNum !== null ? `${(recNum * 100).toFixed(1)}%` : '--';
    if (elThresh) elThresh.textContent = threshPct !== '--' ? `${threshPct}%` : '--';
    if (elVersionInline) elVersionInline.textContent = data.model_version || '--';

    // Colorear metas de KPI dinámicamente (verde si cumple meta regulatoria, ámbar si lote pequeño quedó por debajo)
    container.querySelector('#kpi-mcc-goal')?.classList?.toggle('goal-warn', mccNum !== null && mccNum < 0.55);
    container.querySelector('#kpi-roc-goal')?.classList?.toggle('goal-warn', rocNum !== null && rocNum < 0.85);
    container.querySelector('#kpi-precision-goal')?.classList?.toggle('goal-warn', precNum !== null && precNum < 0.75);
    container.querySelector('#kpi-recall-goal')?.classList?.toggle('goal-warn', recNum !== null && recNum < 0.60);

    if (elRocSub && rocNum !== null) {
      elRocSub.textContent = `Capacidad discriminativa actual del ${(rocNum * 100).toFixed(1)}% para separar perfiles solventes de insolventes.`;
    }
    if (elPrecSub && precNum !== null) {
      elPrecSub.textContent = `${(precNum * 100).toFixed(1)}% de los créditos aprobados corresponden a solicitantes realmente solventes.`;
    }
    if (elRecallSub && recNum !== null) {
      elRecallSub.textContent = `Capta el ${(recNum * 100).toFixed(1)}% del segmento real de altos ingresos (>50K) en el conjunto de prueba.`;
    }

    if (elThreshGoal) elThreshGoal.textContent = threshPct !== '--' ? `Umbral Calibrado: ${threshPct}%` : 'Umbral: No disponible';
    if (elThreshSubtext) elThreshSubtext.textContent = threshPct !== '--'
      ? `El optimizador CRISP-ML(Q) exige ${threshPct}% de certeza para minimizar la mora bajo penalización 3:1.`
      : 'Umbral no configurado.';

    const hasCm = cm && (cm.tn !== undefined || cm.fp !== undefined || cm.fn !== undefined || cm.tp !== undefined);
    const tnVal = (cm.tn !== null && cm.tn !== undefined) ? Number(cm.tn) : 0;
    const fpVal = (cm.fp !== null && cm.fp !== undefined) ? Number(cm.fp) : 0;
    const fnVal = (cm.fn !== null && cm.fn !== undefined) ? Number(cm.fn) : 0;
    const tpVal = (cm.tp !== null && cm.tp !== undefined) ? Number(cm.tp) : 0;

    if (elTn) elTn.textContent = hasCm ? tnVal.toLocaleString() : '--';
    if (elFp) elFp.textContent = hasCm ? fpVal.toLocaleString() : '--';
    if (elFn) elFn.textContent = hasCm ? fnVal.toLocaleString() : '--';
    if (elTp) elTp.textContent = hasCm ? tpVal.toLocaleString() : '--';

    const expectedCost = (3 * fpVal) + (1 * fnVal);
    if (elCost) elCost.textContent = hasCm ? `${expectedCost.toLocaleString()} pts de riesgo (3 × ${fpVal} + 1 × ${fnVal})` : '--';
    if (elTag) elTag.textContent = data.model_version || '--';

    const totalEvals = tnVal + fpVal + fnVal + tpVal;
    const elCmTitle = container.querySelector('#cm-eval-title');
    if (elCmTitle) {
      elCmTitle.textContent = totalEvals > 0 ? `Matriz de Rendimiento Crediticio (${totalEvals.toLocaleString()} Clientes Evaluados)` : 'Matriz de Rendimiento Crediticio';
    }

    if (elBannerSummary && totalEvals > 0) {
      const trainRowsInfo = metrics.training_rows_used
        ? ` (entrenado con <strong>${Number(metrics.training_rows_used).toLocaleString()}</strong> registros reales de BD)`
        : '';
      elBannerSummary.innerHTML = `Este panel expone en tiempo real el rendimiento de la versión <strong>${escapeHtml(data.model_version)}</strong>${trainRowsInfo} sobre una muestra independiente de <strong>${totalEvals.toLocaleString()} solicitudes</strong>, calibrada bajo penalización asimétrica de mora (FP = 3x vs FN = 1x).`;
    }

    if (elCmSubtitle) {
      if (metrics.training_rows_used) {
        elCmSubtitle.textContent = `Evaluación sobre el 20% de prueba (${totalEvals.toLocaleString()} filas) de ${Number(metrics.training_rows_used).toLocaleString()} registros reales (${Number(metrics.csv_rows_used || 0).toLocaleString()} CSV + ${Number(metrics.human_validated_rows_used || 0).toLocaleString()} validados a mano).`;
      } else if (totalEvals > 0) {
        elCmSubtitle.textContent = `Evaluación independiente sobre el 20% de solicitudes no vistas (${totalEvals.toLocaleString()} registros del conjunto de prueba base).`;
      } else {
        elCmSubtitle.textContent = 'Prueba independiente sobre el 20% de solicitudes no vistas durante el entrenamiento.';
      }
    }

    if (elTnDesc) {
      elTnDesc.innerHTML = totalEvals > 0
        ? `<strong>Capital Protegido:</strong> ${tnVal.toLocaleString()} clientes no solventes rechazados a tiempo (~${((tnVal / totalEvals) * 100).toFixed(1)}% de la cartera).`
        : 'Sin evaluaciones registradas.';
    }
    if (elFpDesc) {
      elFpDesc.innerHTML = totalEvals > 0
        ? `<strong>Riesgo Crítico de Mora (Costo 3x):</strong> Solo ${fpVal.toLocaleString()} clientes mal clasificados (~${((fpVal / totalEvals) * 100).toFixed(1)}%).`
        : 'Sin evaluaciones registradas.';
    }
    if (elFnDesc) {
      elFnDesc.innerHTML = totalEvals > 0
        ? `<strong>Costo de Oportunidad Comercial (Costo 1x):</strong> ${fnVal.toLocaleString()} clientes solventes no ofertados (~${((fnVal / totalEvals) * 100).toFixed(1)}%).`
        : 'Sin evaluaciones registradas.';
    }
    if (elTpDesc) {
      elTpDesc.innerHTML = totalEvals > 0
        ? `<strong>Colocación Exitosa:</strong> ${tpVal.toLocaleString()} clientes de alta solvencia aprobados (~${((tpVal / totalEvals) * 100).toFixed(1)}%).`
        : 'Sin evaluaciones registradas.';
    }
    if (elPolicyThresh) {
      const precPhrase = precNum !== null ? ` logrando ${(precNum * 100).toFixed(1)}% de precisión en aprobaciones.` : '.';
      elPolicyThresh.innerHTML = (threshVal !== '--' && hasCm)
        ? `• <strong>Umbral Óptimo Calibrado θ = ${threshVal} (${threshPct}%):</strong> Optimizado contra la función de costo asimétrica (Costo = ${expectedCost.toLocaleString()} pts de riesgo)${precPhrase}`
        : '• <strong>Política Patrimonial:</strong> Optimizado contra la función de costo asimétrica 3:1.';
    }

    // Flash visual sutil al actualizar métricas tras cambio de modelo
    if (animateUpdate && typeof container.querySelectorAll === 'function') {
      container.querySelectorAll('.kpi-card').forEach((card) => {
        card.classList?.remove('kpi-flash');
        void card.offsetWidth;
        card.classList?.add('kpi-flash');
      });
    }

    // Refrescar tabla y selector de versiones
    await loadModelVersionsList(container);
  } catch (err) {
    console.warn('[METRICS] Error al cargar métricas del backend:', err);
  }
}
