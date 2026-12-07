/**
 * HISTORYTABLE.JS — Módulo 3: Panel de Auditoría y Validación Manual (IA vs REAL)
 * - Tabla limpia con 1 botón "Ver detalle / Validar" por fila.
 * - Modal ejecutiva que muestra los 12 atributos completos del solicitante, el dictamen IA
 *   y el formulario manual para ingresar el monto real ($ USD) o clase real (>50K / <=50K).
 */

import { apiService } from '../services/apiService.js';
import { loadTrainingStats } from './retrainCenter.js';

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

let activeHistoryRequestId = 0;

export function clearHistoryView(container) {
  if (!container) return;
  const unauthBox = container.querySelector('#history-unauth');
  const tableWrapper = container.querySelector('#history-table-wrapper');
  const tbody = container.querySelector('#history-tbody');
  const countLabel = container.querySelector('#history-count-label');
  const btnPrev = container.querySelector('#btn-prev-page');
  const btnNext = container.querySelector('#btn-next-page');

  if (unauthBox) unauthBox.classList.remove('hidden');
  if (tableWrapper) tableWrapper.classList.add('hidden');
  if (tbody) tbody.innerHTML = '';
  if (countLabel) countLabel.textContent = 'Acceso protegido por token JWT';
  if (btnPrev) btnPrev.disabled = true;
  if (btnNext) btnNext.disabled = true;
  if (container.dataset) {
    container.dataset.offset = '0';
  }
  closeDetailModal(container);
}

function closeDetailModal(container) {
  const modal = container?.querySelector('#prediction-detail-modal');
  if (modal) modal.classList.add('hidden');
}

export function renderHistoryTable(containerId) {
  const container = document.getElementById(containerId);
  if (!container) return;

  if (!container.dataset) {
    container.dataset = {};
  }
  container.dataset.offset = '0';
  container.dataset.filterSource = 'prediction';
  container.dataset.filterValidation = 'all';
  container.__itemsById = new Map();

  if (typeof window !== 'undefined' && !container.__hasLogoutListener) {
    window.addEventListener('auth:logout', () => {
      clearHistoryView(container);
    });
    container.__hasLogoutListener = true;
  }

  container.innerHTML = `
    <!-- Banner de Cumplimiento Regulatorio -->
    <div class="bank-callout">
      <div class="bank-callout-icon" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
          <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
        </svg>
      </div>
      <div class="bank-callout-text">
        <h4>Libro de Auditoría y Validación Humana (Resultado IA vs Resultado REAL)</h4>
        <p>
          Cada registro en <code>predictions</code> conserva el <strong>Resultado IA</strong> y el <strong>Resultado REAL</strong>. Abra cualquier expediente con <strong>Ver detalle</strong> para inspeccionar los 12 datos completos del solicitante e ingresar el monto real ($ USD) o categoría real que se usará en el próximo reentrenamiento.
        </p>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div>
          <h2 class="card-title">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 14 14"></polyline></svg>
            Panel de Validación Manual y Auditoría
          </h2>
          <p class="card-subtitle" style="margin: 0;">Inspeccione el expediente completo de cada solicitud y registre su resultado REAL confirmado.</p>
        </div>
        <div class="history-filters">
          <select id="history-filter-source" class="history-filter-select" aria-label="Filtrar por origen">
            <option value="prediction" selected>Origen: Predicciones IA</option>
            <option value="all">Origen: Todos (IA + CSV)</option>
            <option value="csv_upload">Origen: Solo Cargas CSV</option>
          </select>
          <select id="history-filter-validation" class="history-filter-select" aria-label="Filtrar por estado de validación real">
            <option value="all">Estado REAL: Todos</option>
            <option value="pending">Pendientes de Validar</option>
            <option value="validated">Ya Validados (REAL)</option>
          </select>
          <button type="button" id="btn-refresh-history" class="btn btn-secondary btn-sm">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
            Refrescar
          </button>
        </div>
      </div>

      <!-- Accesos rápidos del Panel de Validación Manual -->
      <div class="validation-quick-tabs" id="validation-quick-tabs">
        <button type="button" class="quick-tab-btn active" data-preset="ai_all">Predicciones IA (Validar)</button>
        <button type="button" class="quick-tab-btn" data-preset="ai_pending">Solo Pendientes de Validar</button>
        <button type="button" class="quick-tab-btn" data-preset="ai_validated">Ya Validadas a Mano</button>
        <button type="button" class="quick-tab-btn" data-preset="csv_only">Cargas CSV</button>
        <button type="button" class="quick-tab-btn" data-preset="all">Todo en BD</button>
      </div>

      <!-- Estado No Autenticado -->
      <div id="history-unauth" class="hidden" style="text-align: center; padding: 3.5rem 1.5rem; background: linear-gradient(180deg, var(--color-primary-50) 0%, #ffffff 100%); border: 1px dashed var(--color-primary-200); border-radius: var(--radius-lg); margin: 1rem 0;">
        <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" style="margin: 0 auto 1rem; color: var(--color-warning);"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
        <h3 style="margin-bottom: 0.5rem; color: var(--color-primary-900);">Módulo Restringido — Autenticación Requerida</h3>
        <p style="font-size: var(--font-size-sm); color: var(--color-primary-600); max-width: 32rem; margin: 0 auto 1.25rem; line-height: 1.5;">
          Por directivas de secreto bancario y protección de datos financieros, la consulta y validación manual del historial requiere inicio de sesión con token JWT Bearer.
        </p>
        <button type="button" id="btn-login-history" class="btn btn-primary btn-sm">
          Iniciar Sesión como Analista Financiero
        </button>
      </div>

      <!-- Tabla Limpia y Compacta -->
      <div id="history-table-wrapper" class="table-responsive">
        <table class="data-table compact">
          <thead>
            <tr>
              <th style="width: 4.5rem;">ID</th>
              <th>Fecha</th>
              <th>Origen</th>
              <th>Solicitante</th>
              <th>Resultado IA</th>
              <th>Resultado REAL</th>
              <th style="text-align: right;">Expediente</th>
            </tr>
          </thead>
          <tbody id="history-tbody">
            <tr>
              <td colspan="7" style="text-align: center; padding: 2.5rem; color: var(--color-primary-500);">
                Cargando registros auditados...
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Controles de Paginación -->
      <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 1.25rem; font-size: var(--font-size-sm); padding-top: 0.75rem; border-top: 1px solid var(--color-primary-100);">
        <span id="history-count-label" class="text-muted">Cargando registros...</span>
        <div style="display: flex; gap: 0.5rem;">
          <button type="button" id="btn-prev-page" class="btn btn-secondary btn-sm" disabled>Anterior</button>
          <button type="button" id="btn-next-page" class="btn btn-secondary btn-sm" disabled>Siguiente</button>
        </div>
      </div>
    </div>

    <!-- Modal de Expediente Completo y Validación Humana -->
    <div id="prediction-detail-modal" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="detail-modal-title">
      <div class="modal-dialog modal-dialog-wide">
        <div class="modal-header">
          <div>
            <h3 id="detail-modal-title" class="card-title" style="margin: 0;">Expediente de Solicitud #--</h3>
            <span id="detail-modal-meta" class="detail-modal-meta">--</span>
          </div>
          <button type="button" class="btn-close" id="btn-close-detail-modal" aria-label="Cerrar expediente">&times;</button>
        </div>

        <div class="modal-body">
          <!-- Resumen Comparativo: IA vs REAL -->
          <div class="detail-comparison-grid">
            <div class="detail-result-box">
              <span class="detail-box-label">Dictamen Generado por IA</span>
              <div id="detail-ai-result" class="detail-box-value">--</div>
              <span id="detail-ai-sub" class="detail-box-sub">--</span>
            </div>
            <div class="detail-result-box" id="detail-real-box">
              <span class="detail-box-label">Resultado REAL Confirmado (Humano / CSV)</span>
              <div id="detail-real-result" class="detail-box-value">--</div>
              <span id="detail-real-sub" class="detail-box-sub">--</span>
            </div>
          </div>

          <!-- Ficha Completa de los 12 Atributos -->
          <div class="detail-section-title">Datos Completos del Solicitante (12 Variables Evaluadas)</div>
          <div id="detail-features-grid" class="detail-features-grid"></div>

          <!-- Panel de Calificación Manual del Encargado -->
          <div class="detail-validation-panel">
            <div class="detail-section-title" style="margin-top: 0;">Calificación Manual del Encargado (Valor Real)</div>
            <p class="detail-validation-desc">
              Ingrese el <strong>ingreso anual real en dólares ($ USD)</strong> verificado del solicitante (si supera <strong>$50,000 USD</strong> se clasifica automáticamente como <strong>&gt;50K</strong>; de lo contrario <strong>&lt;=50K</strong>), o seleccione directamente la categoría real.
            </p>

            <div class="detail-usd-form">
              <div class="detail-usd-input-wrap">
                <span class="detail-usd-prefix">$</span>
                <input type="number" id="modal-actual-usd-input" class="form-control detail-usd-input" min="0" step="any" placeholder="Ej. 68500 o 32000" aria-label="Ingreso anual real en dólares" />
                <span class="detail-usd-suffix">USD / año</span>
              </div>
              <button type="button" id="btn-modal-save-usd" class="btn btn-primary btn-sm">
                Guardar Monto Real
              </button>
            </div>
            <div id="modal-usd-preview" class="detail-usd-preview"></div>

            <div class="detail-or-divider"><span>o seleccionar categoría real directamente</span></div>

            <div class="detail-quick-class-btns">
              <button type="button" id="btn-modal-set-pos" class="btn btn-secondary btn-sm detail-class-btn pos">
                Calificar como &gt;50K (Solvente)
              </button>
              <button type="button" id="btn-modal-set-neg" class="btn btn-secondary btn-sm detail-class-btn neg">
                Calificar como &lt;=50K (No Califica)
              </button>
            </div>
          </div>
        </div>

        <div class="modal-footer">
          <button type="button" class="btn btn-secondary btn-sm" id="btn-footer-close-detail">Cerrar</button>
        </div>
      </div>
    </div>
  `;

  const pageLimit = 15;
  let currentModalItemId = null;

  const btnRefresh = container.querySelector('#btn-refresh-history');
  const btnPrev = container.querySelector('#btn-prev-page');
  const btnNext = container.querySelector('#btn-next-page');
  const btnLoginHistory = container.querySelector('#btn-login-history');
  const filterSource = container.querySelector('#history-filter-source');
  const filterValidation = container.querySelector('#history-filter-validation');
  const quickTabs = container.querySelector('#validation-quick-tabs');
  const tbody = container.querySelector('#history-tbody');

  // Referencias de la Modal
  const detailModal = container.querySelector('#prediction-detail-modal');
  const btnCloseModal = container.querySelector('#btn-close-detail-modal');
  const btnFooterClose = container.querySelector('#btn-footer-close-detail');
  const modalUsdInput = container.querySelector('#modal-actual-usd-input');
  const modalUsdPreview = container.querySelector('#modal-usd-preview');
  const btnModalSaveUsd = container.querySelector('#btn-modal-save-usd');
  const btnModalSetPos = container.querySelector('#btn-modal-set-pos');
  const btnModalSetNeg = container.querySelector('#btn-modal-set-neg');

  function updateUsdPreview() {
    if (!modalUsdInput || !modalUsdPreview) return;
    const raw = modalUsdInput.value.trim();
    const val = Number(raw);
    if (!raw || !Number.isFinite(val) || val < 0 || val > 100000000) {
      modalUsdPreview.textContent = '';
      modalUsdPreview.className = 'detail-usd-preview';
      return;
    }
    const derived = val > 50000 ? '>50K' : '<=50K';
    modalUsdPreview.textContent = `Clasificación automática para $${val.toLocaleString()} USD/año → ${derived} (${val > 50000 ? 'Solvente' : 'No califica'})`;
    modalUsdPreview.className = `detail-usd-preview ${val > 50000 ? 'pos' : 'neg'}`;
  }

  function populateDetailModal(row) {
    if (!row || !detailModal) return;
    currentModalItemId = row.id;

    const titleEl = detailModal.querySelector('#detail-modal-title');
    const metaEl = detailModal.querySelector('#detail-modal-meta');
    const aiResEl = detailModal.querySelector('#detail-ai-result');
    const aiSubEl = detailModal.querySelector('#detail-ai-sub');
    const realResEl = detailModal.querySelector('#detail-real-result');
    const realSubEl = detailModal.querySelector('#detail-real-sub');
    const featuresGrid = detailModal.querySelector('#detail-features-grid');

    const dateStr = row.created_at ? new Date(row.created_at).toLocaleString() : '--';
    const isCsv = row.source === 'csv_upload';
    if (titleEl) titleEl.textContent = `Expediente de Solicitud #${row.id}`;
    if (metaEl) {
      metaEl.textContent = isCsv
        ? `Registrado: ${dateStr} • Origen: Carga masiva CSV`
        : `Evaluado: ${dateStr} • Modelo: ${row.model_version || 'v_latest'} • Latencia: ${row.latency_ms !== null && row.latency_ms !== undefined ? `${Number(row.latency_ms).toFixed(1)} ms` : '--'}`;
    }

    const hasAi = row.predicted_class === '>50K' || row.predicted_class === '<=50K';
    if (aiResEl) {
      aiResEl.innerHTML = hasAi
        ? `<span class="badge ${row.predicted_class === '>50K' ? 'badge-positive' : 'badge-negative'}">${row.predicted_class === '>50K' ? 'CALIFICA (>50K)' : 'NO CALIFICA (<=50K)'}</span>`
        : '<span class="badge badge-neutral">Sin predicción IA (Carga CSV)</span>';
    }
    if (aiSubEl) {
      aiSubEl.textContent = (row.probability !== null && row.probability !== undefined)
        ? `Probabilidad estimada de solvencia: ${(Number(row.probability) * 100).toFixed(1)}%`
        : 'Este registro ingresó directamente desde un lote CSV histórico.';
    }

    const actualVal = row.actual_class;
    const actualUsd = row.actual_income_usd;
    const usdStr = (actualUsd !== null && actualUsd !== undefined) ? ` — $${Number(actualUsd).toLocaleString()} USD/año` : '';
    if (realResEl) {
      if (actualVal === '>50K') {
        realResEl.innerHTML = `<span class="badge badge-positive">REAL: &gt;50K${escapeHtml(usdStr)}</span>`;
      } else if (actualVal === '<=50K') {
        realResEl.innerHTML = `<span class="badge badge-negative">REAL: &lt;=50K${escapeHtml(usdStr)}</span>`;
      } else {
        realResEl.innerHTML = '<span class="badge badge-warning">Pendiente de Validación</span>';
      }
    }
    if (realSubEl) {
      if (!actualVal) {
        realSubEl.textContent = 'Excluido del reentrenamiento hasta que un humano confirme el valor real.';
      } else if (hasAi) {
        realSubEl.innerHTML = row.predicted_class === actualVal
          ? '<span class="match-tag match-ok">IA Acertó</span> Coincide con la predicción — incluido en reentrenamiento.'
          : '<span class="match-tag match-fixed">Corregido por Humano</span> La IA aprenderá de esta corrección al reentrenar.';
      } else {
        realSubEl.textContent = 'Registro real de CSV habilitado para entrenamiento desde la BD.';
      }
    }

    const inp = row.input_data || {};
    const fieldSpecs = [
      { label: 'Edad', value: inp.age !== undefined ? `${inp.age} años` : '--' },
      { label: 'Género', value: inp.sex || '--' },
      { label: 'Grupo Poblacional', value: inp.race || '--' },
      { label: 'País de Origen', value: inp.native_country || '--' },
      { label: 'Régimen Laboral', value: inp.workclass || '--' },
      { label: 'Ocupación / Cargo', value: inp.occupation || '--' },
      { label: 'Nivel de Instrucción', value: inp.education_num !== undefined ? `${inp.education_num} años` : '--' },
      { label: 'Dedicación Semanal', value: inp.hours_per_week !== undefined ? `${inp.hours_per_week} hrs/sem` : '--' },
      { label: 'Estado Civil', value: inp.marital_status || '--' },
      { label: 'Rol en el Hogar', value: inp.relationship || '--' },
      { label: 'Ganancias de Capital', value: inp.capital_gain !== undefined ? `$${Number(inp.capital_gain).toLocaleString()} USD` : '$0 USD' },
      { label: 'Pérdidas de Capital', value: inp.capital_loss !== undefined ? `$${Number(inp.capital_loss).toLocaleString()} USD` : '$0 USD' },
    ];

    if (featuresGrid) {
      featuresGrid.innerHTML = fieldSpecs
        .map(
          (f) => `
          <div class="detail-feature-item">
            <span class="detail-feature-label">${escapeHtml(f.label)}</span>
            <strong class="detail-feature-value">${escapeHtml(f.value)}</strong>
          </div>`
        )
        .join('');
    }

    if (modalUsdInput) {
      modalUsdInput.value = (actualUsd !== null && actualUsd !== undefined) ? String(actualUsd) : '';
      updateUsdPreview();
    }
    btnModalSetPos?.classList.toggle('selected', actualVal === '>50K');
    btnModalSetNeg?.classList.toggle('selected', actualVal === '<=50K');

    detailModal.classList.remove('hidden');
  }

  async function saveModalValidation(actualClass = null, actualUsd = null) {
    if (!currentModalItemId) return;
    const btns = [btnModalSaveUsd, btnModalSetPos, btnModalSetNeg].filter(Boolean);
    btns.forEach((b) => { b.disabled = true; });
    try {
      const updated = await apiService.updateActualClass(currentModalItemId, actualClass, actualUsd);
      container.__itemsById.set(String(updated.id), updated);
      populateDetailModal(updated);

      const usdMsg = (updated.actual_income_usd !== null && updated.actual_income_usd !== undefined)
        ? ` ($${Number(updated.actual_income_usd).toLocaleString()} USD)`
        : '';
      window.showToast?.(
        `Expediente #${updated.id} actualizado → REAL: ${updated.actual_class}${usdMsg}.`,
        'success'
      );

      const curOff = parseInt(container.dataset.offset || '0', 10);
      await loadHistory(container, pageLimit, curOff, true, true);
      const retrainPane = document.getElementById('tab-retrain');
      if (retrainPane) loadTrainingStats(retrainPane);
    } catch (err) {
      window.showToast?.(`Error al guardar calificación: ${err.message}`, 'error');
    } finally {
      btns.forEach((b) => { b.disabled = false; });
    }
  }

  const submitModalUsd = () => {
    const raw = modalUsdInput?.value?.trim();
    const num = Number(raw);
    if (!raw || !Number.isFinite(num) || num < 0 || num > 100000000) {
      window.showToast?.('Ingrese un monto anual real válido en USD entre 0 y 100,000,000 (ej. 65000 o 32000).', 'error');
      modalUsdInput?.focus();
      return;
    }
    saveModalValidation(null, num);
  };
  modalUsdInput?.addEventListener('input', updateUsdPreview);
  modalUsdInput?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      submitModalUsd();
    }
  });
  btnModalSaveUsd?.addEventListener('click', submitModalUsd);
  btnModalSetPos?.addEventListener('click', () => saveModalValidation('>50K', null));
  btnModalSetNeg?.addEventListener('click', () => saveModalValidation('<=50K', null));

  btnCloseModal?.addEventListener('click', () => closeDetailModal(container));
  btnFooterClose?.addEventListener('click', () => closeDetailModal(container));
  detailModal?.addEventListener('click', (e) => {
    if (e.target === detailModal) closeDetailModal(container);
  });
  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function' && !container.__hasEscListener) {
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') closeDetailModal(container);
    });
    container.__hasEscListener = true;
  }

  function syncQuickTabs() {
    if (!quickTabs) return;
    const src = container.dataset.filterSource || 'prediction';
    const val = container.dataset.filterValidation || 'all';
    let preset = 'all';
    if (src === 'prediction' && val === 'all') preset = 'ai_all';
    else if (src === 'prediction' && val === 'pending') preset = 'ai_pending';
    else if (src === 'prediction' && val === 'validated') preset = 'ai_validated';
    else if (src === 'csv_upload') preset = 'csv_only';
    quickTabs.querySelectorAll('.quick-tab-btn').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-preset') === preset);
    });
  }

  quickTabs?.addEventListener('click', (e) => {
    const btn = e.target.closest ? e.target.closest('button[data-preset]') : null;
    if (!btn) return;
    const preset = btn.getAttribute('data-preset');
    let src = 'all';
    let val = 'all';
    if (preset === 'ai_all') { src = 'prediction'; val = 'all'; }
    else if (preset === 'ai_pending') { src = 'prediction'; val = 'pending'; }
    else if (preset === 'ai_validated') { src = 'prediction'; val = 'validated'; }
    else if (preset === 'csv_only') { src = 'csv_upload'; val = 'all'; }

    container.dataset.filterSource = src;
    container.dataset.filterValidation = val;
    container.dataset.offset = '0';
    if (filterSource) filterSource.value = src;
    if (filterValidation) filterValidation.value = val;
    syncQuickTabs();
    loadHistory(container, pageLimit, 0, false, true);
  });

  btnRefresh.addEventListener('click', () => {
    const curOff = parseInt(container.dataset.offset || '0', 10);
    loadHistory(container, pageLimit, curOff, false, true);
  });
  btnLoginHistory?.addEventListener('click', () => window.openLoginModal?.());

  filterSource?.addEventListener('change', () => {
    container.dataset.filterSource = filterSource.value;
    container.dataset.offset = '0';
    syncQuickTabs();
    loadHistory(container, pageLimit, 0, false, true);
  });

  filterValidation?.addEventListener('change', () => {
    container.dataset.filterValidation = filterValidation.value;
    container.dataset.offset = '0';
    syncQuickTabs();
    loadHistory(container, pageLimit, 0, false, true);
  });

  btnPrev.addEventListener('click', () => {
    let curOff = parseInt(container.dataset.offset || '0', 10);
    if (curOff >= pageLimit) {
      curOff -= pageLimit;
      container.dataset.offset = String(curOff);
      loadHistory(container, pageLimit, curOff, false, true);
    }
  });

  btnNext.addEventListener('click', () => {
    let curOff = parseInt(container.dataset.offset || '0', 10);
    curOff += pageLimit;
    container.dataset.offset = String(curOff);
    loadHistory(container, pageLimit, curOff, false, true);
  });

  // Abrir modal de detalle al hacer clic en "Ver detalle / Validar"
  tbody.addEventListener('click', (e) => {
    const detailBtn = e.target.closest ? e.target.closest('button[data-action="open-detail"]') : null;
    if (!detailBtn) return;
    const predId = detailBtn.getAttribute('data-pred-id');
    const row = container.__itemsById?.get(String(predId));
    if (row) {
      populateDetailModal(row);
    }
  });

  loadHistory(container, pageLimit, 0);
}

export async function loadHistory(container, limit = 15, offset = null, isSilent = false, forceRender = false) {
  const unauthBox = container.querySelector('#history-unauth');
  const tableWrapper = container.querySelector('#history-table-wrapper');
  const tbody = container.querySelector('#history-tbody');
  const countLabel = container.querySelector('#history-count-label');
  const btnPrev = container.querySelector('#btn-prev-page');
  const btnNext = container.querySelector('#btn-next-page');
  const btnRefresh = container.querySelector('#btn-refresh-history');

  const storedOffset = parseInt(container?.dataset?.offset || '0', 10);
  const effectiveOffset = (offset !== null && offset !== undefined) ? offset : storedOffset;
  const sourceFilter = container?.dataset?.filterSource || 'prediction';
  const validationFilter = container?.dataset?.filterValidation || 'all';

  if (container?.dataset) {
    container.dataset.offset = String(effectiveOffset);
  }

  if (!apiService.isAuthenticated()) {
    clearHistoryView(container);
    return;
  }

  unauthBox.classList.add('hidden');
  tableWrapper.classList.remove('hidden');

  const requestId = ++activeHistoryRequestId;
  const hasExistingRows = tbody && tbody.querySelectorAll('tr[data-id]').length > 0;
  const shouldBeSilent = isSilent || hasExistingRows;

  if (btnRefresh) {
    btnRefresh.classList.add('btn-refreshing');
  }

  try {
    if (!shouldBeSilent) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align: center; padding: 2rem;">Cargando registros desde Supabase...</td></tr>`;
    }

    const resp = await apiService.getHistory(limit, effectiveOffset, {
      source: sourceFilter,
      validation_status: validationFilter,
    });

    if (!apiService.isAuthenticated()) {
      clearHistoryView(container);
      return;
    }

    const currentDatasetOffset = parseInt(container?.dataset?.offset || '0', 10);
    if (requestId !== activeHistoryRequestId || currentDatasetOffset !== effectiveOffset) {
      return;
    }

    const items = Array.isArray(resp) ? resp : (resp.items || []);
    const count = items.length;

    if (!container.__itemsById) container.__itemsById = new Map();
    items.forEach((item) => container.__itemsById.set(String(item.id), item));

    if (items.length === 0) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align: center; padding: 2.5rem; color: var(--color-primary-600); font-size: var(--font-size-body);">No se encontraron registros para el filtro seleccionado.</td></tr>`;
      countLabel.textContent = effectiveOffset === 0 ? 'Sin registros en este filtro' : `Página vacía (desplazamiento: ${effectiveOffset})`;
      btnPrev.disabled = effectiveOffset === 0;
      btnNext.disabled = true;
      return;
    }

    const currentSig = Array.from(tbody.querySelectorAll('tr[data-id]'))
      .map((el) => `${el.getAttribute('data-id')}:${el.getAttribute('data-actual') || ''}:${el.getAttribute('data-usd') || ''}`)
      .join(',');
    const newSig = items.map((r) => `${r.id}:${r.actual_class || ''}:${r.actual_income_usd ?? ''}`).join(',');

    if (forceRender || currentSig !== newSig) {
      tbody.innerHTML = items.map((row) => {
        const isCsv = row.source === 'csv_upload';
        const originBadge = isCsv
          ? '<span class="badge badge-neutral">CSV</span>'
          : '<span class="badge badge-bank">IA</span>';

        const hasAiPred = row.predicted_class === '>50K' || row.predicted_class === '<=50K';
        const isAiSolvent = row.predicted_class === '>50K';
        const probText = (row.probability !== null && row.probability !== undefined)
          ? ` (${(Number(row.probability) * 100).toFixed(1)}%)`
          : '';
        const aiCellHtml = hasAiPred
          ? `<span class="badge ${isAiSolvent ? 'badge-positive' : 'badge-negative'}">${escapeHtml(row.predicted_class)}${escapeHtml(probText)}</span>`
          : '<span class="badge badge-neutral">— CSV</span>';

        const actualVal = row.actual_class;
        const actualUsd = row.actual_income_usd;
        const usdTag = (actualUsd !== null && actualUsd !== undefined)
          ? ` · $${Number(actualUsd).toLocaleString()}`
          : '';

        let actualBadgeHtml = '<span class="badge badge-warning">Pendiente</span>';
        if (actualVal === '>50K') {
          actualBadgeHtml = `<span class="badge badge-positive">&gt;50K${escapeHtml(usdTag)}</span>`;
        } else if (actualVal === '<=50K') {
          actualBadgeHtml = `<span class="badge badge-negative">&lt;=50K${escapeHtml(usdTag)}</span>`;
        }

        let matchBadgeHtml = '';
        if (hasAiPred && actualVal) {
          matchBadgeHtml = row.predicted_class === actualVal
            ? '<span class="match-tag match-ok">Acertó</span>'
            : '<span class="match-tag match-fixed">Corregido</span>';
        }

        const dateStr = new Date(row.created_at).toLocaleString();
        const inp = row.input_data || {};
        const btnLabel = actualVal ? 'Ver detalle' : 'Revisar y Validar';
        const btnCls = actualVal ? 'btn-secondary' : 'btn-primary';

        return `
          <tr data-id="${escapeHtml(row.id)}" data-actual="${escapeHtml(actualVal || '')}" data-usd="${escapeHtml(actualUsd ?? '')}">
            <td><strong style="color: var(--color-accent-600); font-weight: 700;">#${escapeHtml(row.id)}</strong></td>
            <td style="white-space: nowrap; font-size: 0.8125rem; color: var(--color-primary-700);">${escapeHtml(dateStr)}</td>
            <td>${originBadge}</td>
            <td style="font-size: 0.84rem;">
              <strong style="color: var(--color-primary-900);">${escapeHtml(inp.age ?? '--')} años</strong> · ${escapeHtml(inp.occupation || 'N/A')}<br/>
              <span style="color: var(--color-primary-500); font-size: 0.77rem;">${escapeHtml(inp.workclass || 'N/A')} · ${escapeHtml(inp.education_num ?? '--')} años estudio · ${escapeHtml(inp.hours_per_week ?? '--')}h/sem</span>
            </td>
            <td>${aiCellHtml}</td>
            <td>
              <div style="display: inline-flex; flex-wrap: wrap; gap: 0.35rem; align-items: center;">
                ${actualBadgeHtml}
                ${matchBadgeHtml}
              </div>
            </td>
            <td style="text-align: right; white-space: nowrap;">
              <button type="button" class="btn ${btnCls} btn-sm" data-action="open-detail" data-pred-id="${escapeHtml(row.id)}">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle></svg>
                ${btnLabel}
              </button>
            </td>
          </tr>
        `;
      }).join('');
    }

    countLabel.textContent = `Mostrando ${effectiveOffset + 1} a ${effectiveOffset + count} registros en Supabase`;
    btnPrev.disabled = effectiveOffset === 0;
    btnNext.disabled = count < limit;

  } catch (err) {
    if (requestId !== activeHistoryRequestId) return;
    if (!apiService.isAuthenticated()) {
      clearHistoryView(container);
      return;
    }
    if (!shouldBeSilent) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align: center; padding: 2rem; color: var(--color-negative);" id="history-err-cell"></td></tr>`;
      const errCell = tbody.querySelector('#history-err-cell');
      if (errCell) {
        errCell.textContent = `Error al cargar auditoría: ${err.message || 'Error de conexión'}`;
      }
      countLabel.textContent = 'Error de conexión';
    }
  } finally {
    if (requestId === activeHistoryRequestId && btnRefresh) {
      btnRefresh.classList.remove('btn-refreshing');
    }
  }
}
