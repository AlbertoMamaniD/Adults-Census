/**
 * HISTORYTABLE.JS — Módulo 3: Historial Unificado en BD y Validación Humana (IA vs REAL)
 * - Muestra las 2 columnas de resultado: Resultado IA (predicted_class) y Resultado REAL (actual_class).
 * - Permite ingresar o corregir el resultado REAL a mano para habilitar registros al reentrenamiento.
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
          Cada registro en <code>predictions</code> conserva dos columnas de resultado: el <strong>Resultado IA</strong> (generado automáticamente en <code>/predict</code>, vacío en cargas CSV) y el <strong>Resultado REAL</strong> (cargado por CSV o confirmado a mano por un analista). Al reentrenar, el sistema utiliza <strong>exclusivamente filas con Resultado REAL confirmado</strong>.
        </p>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div>
          <h2 class="card-title">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 14 14"></polyline></svg>
            Panel de Validación Manual y Auditoría (IA vs REAL)
          </h2>
          <p class="card-subtitle" style="margin: 0;">El encargado revisa aquí cada predicción de la IA e ingresa el resultado REAL manualmente para habilitarla al reentrenamiento.</p>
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

      <!-- Tabla de Datos Bancaria (2 columnas de resultado: IA y REAL) -->
      <div id="history-table-wrapper" class="table-responsive">
        <table class="data-table compact">
          <thead>
            <tr>
              <th style="width: 4.5rem;">ID</th>
              <th>Fecha (UTC)</th>
              <th>Origen</th>
              <th>Perfil Evaluado (Edad / Cargo / Estudios)</th>
              <th>Prob. IA</th>
              <th>Resultado IA</th>
              <th>Resultado REAL (Humano / CSV)</th>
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
  `;

  const pageLimit = 15;

  const btnRefresh = container.querySelector('#btn-refresh-history');
  const btnPrev = container.querySelector('#btn-prev-page');
  const btnNext = container.querySelector('#btn-next-page');
  const btnLoginHistory = container.querySelector('#btn-login-history');
  const filterSource = container.querySelector('#history-filter-source');
  const filterValidation = container.querySelector('#history-filter-validation');
  const quickTabs = container.querySelector('#validation-quick-tabs');
  const tbody = container.querySelector('#history-tbody');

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

  // Delegación de eventos para validación manual (por monto real en $ USD o por botón directo)
  tbody.addEventListener('click', async (e) => {
    const saveNumBtn = e.target.closest ? e.target.closest('button[data-action="save-actual-usd"]') : null;
    if (saveNumBtn) {
      const predId = saveNumBtn.getAttribute('data-pred-id');
      const rowEl = saveNumBtn.closest('tr');
      const inputEl = rowEl?.querySelector('input[data-role="actual-usd-input"]');
      const rawVal = inputEl?.value?.trim();
      if (!predId || rawVal === undefined || rawVal === '') {
        window.showToast?.('Ingrese el monto anual real en USD (ej. 65000 o 32000).', 'error');
        inputEl?.focus();
        return;
      }
      const numVal = Number(rawVal);
      if (isNaN(numVal) || numVal < 0) {
        window.showToast?.('El monto real debe ser un número mayor o igual a 0.', 'error');
        inputEl?.focus();
        return;
      }

      saveNumBtn.disabled = true;
      try {
        const updated = await apiService.updateActualClass(predId, null, numVal);
        window.showToast?.(
          `Registro #${predId}: Ingreso real $${numVal.toLocaleString()} USD guardado → Clase REAL: ${updated.actual_class}.`,
          'success'
        );
        const curOff = parseInt(container.dataset.offset || '0', 10);
        await loadHistory(container, pageLimit, curOff, true, true);
        const retrainPane = document.getElementById('tab-retrain');
        if (retrainPane) loadTrainingStats(retrainPane);
      } catch (err) {
        window.showToast?.(`Error al guardar monto real: ${err.message}`, 'error');
        saveNumBtn.disabled = false;
      }
      return;
    }

    const btn = e.target.closest ? e.target.closest('button[data-action="set-actual"]') : null;
    if (!btn) return;

    const predId = btn.getAttribute('data-pred-id');
    const actualVal = btn.getAttribute('data-actual-val');
    if (!predId || !actualVal) return;

    const rowEl = btn.closest('tr');
    const siblingBtns = rowEl ? rowEl.querySelectorAll('button[data-action="set-actual"]') : [btn];
    siblingBtns.forEach((b) => { b.disabled = true; });

    try {
      await apiService.updateActualClass(predId, actualVal, null);
      window.showToast?.(
        `Registro #${predId}: Resultado REAL "${actualVal}" guardado. Habilitado para reentrenamiento.`,
        'success'
      );
      const curOff = parseInt(container.dataset.offset || '0', 10);
      await loadHistory(container, pageLimit, curOff, true, true);
      const retrainPane = document.getElementById('tab-retrain');
      if (retrainPane) loadTrainingStats(retrainPane);
    } catch (err) {
      window.showToast?.(`Error al registrar resultado real: ${err.message}`, 'error');
      siblingBtns.forEach((b) => { b.disabled = false; });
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
  const sourceFilter = container?.dataset?.filterSource || 'all';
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
          ? '<span class="badge badge-neutral">Carga CSV</span>'
          : `<span class="badge badge-bank">IA (${escapeHtml(row.model_version || 'v_latest')})</span>`;

        const hasAiPred = row.predicted_class === '>50K' || row.predicted_class === '<=50K';
        const isAiSolvent = row.predicted_class === '>50K';
        const aiCellHtml = hasAiPred
          ? `<span class="badge ${isAiSolvent ? 'badge-positive' : 'badge-negative'}">${isAiSolvent ? 'CALIFICA (>50K)' : 'NO CALIFICA (<=50K)'}</span>`
          : '<span class="badge badge-neutral" title="Ingresado desde CSV sin inferencia IA">— (Carga CSV)</span>';

        const probCellHtml = (row.probability !== null && row.probability !== undefined)
          ? `<div style="font-weight: 700; color: ${isAiSolvent ? 'var(--color-positive)' : 'var(--color-negative)'}; font-size: 0.9375rem;">${escapeHtml((row.probability * 100).toFixed(1))}%</div>`
          : '<span style="color: var(--color-primary-400); font-size: 0.8125rem;">N/A</span>';

        const actualVal = row.actual_class;
        const actualUsd = row.actual_income_usd;
        const usdTag = (actualUsd !== null && actualUsd !== undefined)
          ? ` ($${Number(actualUsd).toLocaleString()} USD)`
          : '';

        let actualBadgeHtml = '<span class="badge badge-warning">Pendiente (Excluido)</span>';
        if (actualVal === '>50K') {
          actualBadgeHtml = `<span class="badge badge-positive">REAL: &gt;50K${escapeHtml(usdTag)}</span>`;
        } else if (actualVal === '<=50K') {
          actualBadgeHtml = `<span class="badge badge-negative">REAL: &lt;=50K${escapeHtml(usdTag)}</span>`;
        }

        // Indicador claro de coincidencia IA vs REAL cuando existen ambos
        let matchBadgeHtml = '';
        if (hasAiPred && actualVal) {
          if (row.predicted_class === actualVal) {
            matchBadgeHtml = '<span class="match-tag match-ok">IA Acertó</span>';
          } else {
            matchBadgeHtml = '<span class="match-tag match-fixed">Corregido por Humano</span>';
          }
        }

        const dateStr = new Date(row.created_at).toLocaleString();
        const inp = row.input_data || {};

        return `
          <tr data-id="${escapeHtml(row.id)}" data-actual="${escapeHtml(actualVal || '')}" data-usd="${escapeHtml(actualUsd ?? '')}">
            <td><strong style="color: var(--color-accent-600); font-weight: 700;">#${escapeHtml(row.id)}</strong></td>
            <td style="white-space: nowrap; font-size: 0.8125rem;">${escapeHtml(dateStr)}</td>
            <td>${originBadge}</td>
            <td style="font-size: 0.85rem;">
              <strong style="color: var(--color-primary-900);">${escapeHtml(inp.age ?? '--')} años</strong> | ${escapeHtml(inp.occupation || 'N/A')}<br/>
              <span style="color: var(--color-primary-600); font-size: 0.78rem;">${escapeHtml(inp.workclass || 'N/A')} • ${escapeHtml(inp.education_num ?? '--')} años estudio • ${escapeHtml(inp.hours_per_week ?? '--')}h/sem</span>
            </td>
            <td>${probCellHtml}</td>
            <td>${aiCellHtml}</td>
            <td>
              <div class="actual-class-cell">
                <div style="display: flex; flex-wrap: wrap; gap: 0.3rem; align-items: center;">
                  ${actualBadgeHtml}
                  ${matchBadgeHtml}
                </div>
                <div class="actual-usd-row">
                  <input type="number" class="actual-usd-input" data-role="actual-usd-input" min="0" step="any" placeholder="Ingreso real $ USD" value="${escapeHtml(actualUsd ?? '')}" aria-label="Ingreso anual real en dólares" />
                  <button type="button" class="btn-validate save-usd" data-action="save-actual-usd" data-pred-id="${escapeHtml(row.id)}" title="Guardar monto real en USD (>50000 clasifica como >50K)">
                    Guardar $
                  </button>
                </div>
                <div class="actual-class-actions">
                  <button type="button" class="btn-validate pos ${actualVal === '>50K' ? 'selected' : ''}" data-action="set-actual" data-pred-id="${escapeHtml(row.id)}" data-actual-val=">50K" title="Marcar directamente como >50K">
                    &gt;50K
                  </button>
                  <button type="button" class="btn-validate neg ${actualVal === '<=50K' ? 'selected' : ''}" data-action="set-actual" data-pred-id="${escapeHtml(row.id)}" data-actual-val="<=50K" title="Marcar directamente como <=50K">
                    &lt;=50K
                  </button>
                </div>
              </div>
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
