/**
 * TEST_COMPONENTS.TEST.JS — Pruebas Unitarias de Renderizado de Componentes
 */

import { describe, it, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { setupBrowserEnvironment, MockElement } from './setup.js';

setupBrowserEnvironment();
import { renderNavbar } from '../src/components/navbar.js';
import { renderPredictor } from '../src/components/predictor.js';
import { renderMetricsDashboard, loadMetricsData } from '../src/components/metricsDashboard.js';
import { apiService } from '../src/services/apiService.js';
import { renderHistoryTable } from '../src/components/historyTable.js';
import { renderRetrainCenter } from '../src/components/retrainCenter.js';

describe('Componentes del Frontend — Pruebas de Renderizado e Inyección DOM', () => {
  beforeEach(() => {
    globalThis.document.reset();
  });

  it('1. renderNavbar debe renderizar el encabezado y las 4 pestañas de navegación', () => {
    const root = new MockElement('header', 'navbar-root');
    globalThis.document._registerElement(root);

    renderNavbar('navbar-root');

    assert.ok(root.innerHTML.includes('Precalificación Crediticia'));
    assert.ok(root.innerHTML.includes('CRISP-ML(Q)'));
    assert.ok(globalThis.document.getElementById('system-status-pill') !== null);
    assert.ok(globalThis.document.getElementById('auth-btn') !== null);

    const tabs = root.querySelectorAll('nav-tab-btn');
    assert.equal(tabs.length, 4, 'Debe haber exactamente 4 pestañas de navegación');
  });

  it('2. renderPredictor debe renderizar los 12 campos censales y botones de ejemplo', () => {
    const root = new MockElement('section', 'tab-predictor');
    globalThis.document._registerElement(root);

    renderPredictor('tab-predictor');

    assert.ok(globalThis.document.getElementById('prediction-form') !== null);
    assert.ok(globalThis.document.getElementById('btn-sample-solvent') !== null);
    assert.ok(globalThis.document.getElementById('btn-sample-risk') !== null);
    assert.ok(globalThis.document.getElementById('btn-predict') !== null);

    // Verificar las 12 características requeridas
    const requiredFields = [
      'age', 'workclass', 'education_num', 'marital_status',
      'occupation', 'relationship', 'race', 'sex',
      'capital_gain', 'capital_loss', 'hours_per_week', 'native_country'
    ];

    requiredFields.forEach(field => {
      assert.ok(globalThis.document.getElementById(field) !== null, `Debe existir el input para '${field}'`);
    });
  });

  it('3. renderMetricsDashboard debe renderizar las tarjetas KPI y la matriz de confusión', () => {
    const root = new MockElement('section', 'tab-metrics');
    globalThis.document._registerElement(root);

    renderMetricsDashboard('tab-metrics');

    assert.ok(globalThis.document.getElementById('kpi-mcc') !== null);
    assert.ok(globalThis.document.getElementById('kpi-roc-auc') !== null);
    assert.ok(globalThis.document.getElementById('kpi-precision') !== null);
    assert.ok(globalThis.document.getElementById('kpi-recall') !== null);
    assert.ok(globalThis.document.getElementById('kpi-threshold') !== null);

    // Celdas de la matriz de confusión
    assert.ok(globalThis.document.getElementById('cm-tn') !== null);
    assert.ok(globalThis.document.getElementById('cm-fp') !== null);
    assert.ok(globalThis.document.getElementById('cm-fn') !== null);
    assert.ok(globalThis.document.getElementById('cm-tp') !== null);
  });

  it('4. renderHistoryTable debe renderizar la tabla, estado no autenticado y paginación', () => {
    const root = new MockElement('section', 'tab-history');
    globalThis.document._registerElement(root);

    renderHistoryTable('tab-history');

    assert.ok(globalThis.document.getElementById('history-tbody') !== null);
    assert.ok(globalThis.document.getElementById('history-unauth') !== null);
    assert.ok(globalThis.document.getElementById('btn-refresh-history') !== null);
    assert.ok(globalThis.document.getElementById('btn-prev-page') !== null);
    assert.ok(globalThis.document.getElementById('btn-next-page') !== null);
  });

  it('5. renderRetrainCenter debe renderizar el uploader drag & drop, estadísticas BD, consola WS y botón de acción', () => {
    const root = new MockElement('section', 'tab-retrain');
    globalThis.document._registerElement(root);

    renderRetrainCenter('tab-retrain');

    assert.ok(globalThis.document.getElementById('csv-dropzone') !== null);
    assert.ok(globalThis.document.getElementById('csv-file-input') !== null);
    assert.ok(globalThis.document.getElementById('btn-start-retrain') !== null);
    assert.ok(globalThis.document.getElementById('ws-terminal') !== null);
    assert.ok(globalThis.document.getElementById('retrain-progress-bar') !== null);
    assert.ok(globalThis.document.getElementById('ws-status-badge') !== null);
    assert.ok(globalThis.document.getElementById('stat-trainable-records') !== null);
    assert.ok(globalThis.document.getElementById('stat-human-validated') !== null);
  });

  it('6. loadMetricsData debe mostrar 0.0% en métricas legítimas de valor cero (Qodo Finding 2)', async () => {
    const root = new MockElement('section', 'tab-metrics');
    globalThis.document._registerElement(root);

    // Simular respuesta del backend antes de renderizar para aislar incluso con servidor local encendido
    const originalGetMetrics = apiService.getMetrics;
    const originalGetModels = apiService.getModels;
    apiService.getModels = async () => [];
    apiService.getMetrics = async () => ({
      model_version: 'v_zero_test',
      threshold: 0.50,
      metrics: {
        mcc: 0.0,
        roc_auc: 0.50,
        precision: 0.0,
        recall: 0.0,
        confusion_matrix: { tn: 100, fp: 0, fn: 50, tp: 0 }
      }
    });

    try {
      renderMetricsDashboard('tab-metrics');
      await loadMetricsData(root);

      const elPrec = root.querySelector('#kpi-precision');
      const elMcc = root.querySelector('#kpi-mcc');
      const elRecall = root.querySelector('#kpi-recall');

      assert.strictEqual(elPrec.textContent, '0.0%');
      assert.strictEqual(elMcc.textContent, '0.0000');
      assert.strictEqual(elRecall.textContent, '0.0%');
    } finally {
      apiService.getMetrics = originalGetMetrics;
      apiService.getModels = originalGetModels;
    }
  });

  it('7. loadMetricsData debe calcular evaluaciones dinámicas en la matriz de confusión (Qodo Finding 9)', async () => {
    const root = new MockElement('section', 'tab-metrics');
    globalThis.document._registerElement(root);

    const originalGetMetrics = apiService.getMetrics;
    const originalGetModels = apiService.getModels;
    apiService.getModels = async () => [];
    apiService.getMetrics = async () => ({
      model_version: 'v_eval_test',
      threshold: 0.65,
      metrics: {
        mcc: 0.60,
        roc_auc: 0.91,
        precision: 0.75,
        recall: 0.60,
        confusion_matrix: { tn: 1500, fp: 100, fn: 200, tp: 700 }
      }
    });

    try {
      renderMetricsDashboard('tab-metrics');
      await loadMetricsData(root);

      const elTitle = root.querySelector('#cm-eval-title');
      assert.strictEqual(elTitle.textContent, `Matriz de Rendimiento Crediticio (${(2500).toLocaleString()} Clientes Evaluados)`);
      assert.match(elTitle.textContent, /Matriz de Rendimiento Crediticio \(2[.,\s]?500 Clientes Evaluados\)/);
    } finally {
      apiService.getMetrics = originalGetMetrics;
      apiService.getModels = originalGetModels;
    }
  });

  it('8. clearHistoryView debe purgar registros y restaurar estado no autenticado (Qodo Finding 1)', () => {
    const root = new MockElement('section', 'tab-history');
    globalThis.document._registerElement(root);
    renderHistoryTable('tab-history');

    const tbody = root.querySelector('#history-tbody');
    tbody.innerHTML = '<tr data-id="1"><td>Registro confidencial</td></tr>';
    const unauth = root.querySelector('#history-unauth');
    const tableWrapper = root.querySelector('#history-table-wrapper');
    unauth.classList.add('hidden');
    tableWrapper.classList.remove('hidden');

    // Simular evento global de logout
    globalThis.window.dispatchEvent(new Event('auth:logout'));

    assert.equal(tbody.innerHTML, '');
    assert.equal(unauth.classList.contains('hidden'), false);
    assert.equal(tableWrapper.classList.contains('hidden'), true);
  });

  it('9. predictor debe limpiar validación previa y mostrar #result-error si falla una nueva evaluación (Qodo PR #7 #4)', async () => {
    const root = new MockElement('section', 'tab-predictor');
    globalThis.document._registerElement(root);
    renderPredictor('tab-predictor');

    const form = root.querySelector('#prediction-form');
    form.checkValidity = () => true;
    form.reportValidity = () => true;
    const fields = {
      age: '45',
      workclass: 'Private',
      education_num: '13',
      marital_status: 'Married-civ-spouse',
      occupation: 'Exec-managerial',
      relationship: 'Husband',
      race: 'White',
      sex: 'Male',
      capital_gain: '15000',
      capital_loss: '0',
      hours_per_week: '50',
      native_country: 'United-States',
    };
    for (const [k, v] of Object.entries(fields)) {
      form[k] = { value: v };
    }

    const originalPredict = apiService.predict;
    const originalUpdateActual = apiService.updateActualClass;
    const originalIsAuth = apiService.isAuthenticated;
    let updateCalled = false;
    apiService.isAuthenticated = () => true;
    apiService.updateActualClass = async () => {
      updateCalled = true;
      return {};
    };

    try {
      // 1. Primera evaluación exitosa: habilita la caja de validación humana
      apiService.predict = async () => ({
        prediction_id: 77,
        predicted_class: '>50K',
        probability: 0.92,
        threshold_applied: 0.77,
        latency_ms: 10.5,
        model_version: 'v_test',
      });
      await form.eventListeners.submit[0]({ preventDefault() {} });

      const resultContent = root.querySelector('#result-content');
      const resultError = root.querySelector('#result-error');
      const validationBox = root.querySelector('#predict-validation-box');
      const btnConfirmPos = root.querySelector('#btn-confirm-real-pos');
      assert.equal(resultContent.classList.contains('hidden'), false);
      assert.equal(validationBox.classList.contains('hidden'), false);
      assert.equal(resultError.classList.contains('hidden'), true);

      // 2. Segunda evaluación fallida: oculta el resultado previo y bloquea la validación del ID 77
      apiService.predict = async () => {
        throw new Error('Error simulado 500 de inferencia');
      };
      await form.eventListeners.submit[0]({ preventDefault() {} });

      assert.equal(resultContent.classList.contains('hidden'), true);
      assert.equal(validationBox.classList.contains('hidden'), true);
      assert.equal(resultError.classList.contains('hidden'), false);
      assert.equal(btnConfirmPos.disabled, true);

      // Incluso autenticado y disparando click en validar, lastPredictionId fue limpiado y no llama al backend
      if (btnConfirmPos.eventListeners.click) {
        await btnConfirmPos.eventListeners.click[0]();
      }
      assert.equal(updateCalled, false);
    } finally {
      apiService.predict = originalPredict;
      apiService.updateActualClass = originalUpdateActual;
      apiService.isAuthenticated = originalIsAuth;
    }
  });

  it('10. predictor no debe perder el resultado ni validación más reciente cuando un envío previo falla fuera de orden (Qodo PR #7 #6)', async () => {
    const root = new MockElement('section', 'tab-predictor');
    globalThis.document._registerElement(root);
    renderPredictor('tab-predictor');

    const form = root.querySelector('#prediction-form');
    form.checkValidity = () => true;
    form.reportValidity = () => true;
    const fields = {
      age: '45',
      workclass: 'Private',
      education_num: '13',
      marital_status: 'Married-civ-spouse',
      occupation: 'Exec-managerial',
      relationship: 'Husband',
      race: 'White',
      sex: 'Male',
      capital_gain: '15000',
      capital_loss: '0',
      hours_per_week: '50',
      native_country: 'United-States',
    };
    for (const [k, v] of Object.entries(fields)) {
      form[k] = { value: v };
    }

    const originalPredict = apiService.predict;
    const originalUpdateActual = apiService.updateActualClass;
    const originalIsAuth = apiService.isAuthenticated;
    const originalGetHistory = apiService.getHistory;
    const originalGetStats = apiService.getTrainingStats;
    let validatedTargetId = null;
    apiService.isAuthenticated = () => true;
    apiService.getHistory = async () => [];
    apiService.getTrainingStats = async () => ({
      total_records: 0, csv_records: 0, ai_predictions: 0,
      human_validated_predictions: 0, pending_validation_predictions: 0,
      trainable_records: 0, trainable_positive: 0, trainable_negative: 0,
    });
    apiService.updateActualClass = async (id) => {
      validatedTargetId = id;
      return { id, actual_class: '>50K' };
    };

    let rejectFirst;
    let resolveSecond;
    let callCount = 0;
    apiService.predict = () => {
      callCount += 1;
      if (callCount === 1) {
        return new Promise((_, reject) => {
          rejectFirst = reject;
        });
      }
      return new Promise((resolve) => {
        resolveSecond = resolve;
      });
    };

    try {
      // Disparar envío 1 (lento, fallará después) y envío 2 (más nuevo, tendrá éxito primero)
      const p1 = form.eventListeners.submit[0]({ preventDefault() {} });
      const p2 = form.eventListeners.submit[0]({ preventDefault() {} });

      // Resolver primero el envío 2 (más reciente)
      resolveSecond({
        prediction_id: 88,
        predicted_class: '>50K',
        probability: 0.94,
        threshold_applied: 0.77,
        latency_ms: 9.1,
        model_version: 'v_newer',
      });
      await p2;

      // Ahora falla el envío 1 (antiguo) fuera de orden
      rejectFirst(new Error('Timeout antiguo del envío 1'));
      await p1;

      const resultContent = root.querySelector('#result-content');
      const resultError = root.querySelector('#result-error');
      const validationBox = root.querySelector('#predict-validation-box');
      const btnConfirmPos = root.querySelector('#btn-confirm-real-pos');
      const btnPredict = root.querySelector('#btn-predict');

      // El resultado del envío 2 debe seguir visible y su validación activa para el ID 88
      assert.equal(resultContent.classList.contains('hidden'), false);
      assert.equal(validationBox.classList.contains('hidden'), false);
      assert.equal(resultError.classList.contains('hidden'), true);
      assert.equal(btnConfirmPos.disabled, false);
      assert.equal(btnPredict.disabled, false);

      await btnConfirmPos.eventListeners.click[0]();
      assert.equal(validatedTargetId, 88);
    } finally {
      apiService.predict = originalPredict;
      apiService.updateActualClass = originalUpdateActual;
      apiService.isAuthenticated = originalIsAuth;
      apiService.getHistory = originalGetHistory;
      apiService.getTrainingStats = originalGetStats;
    }
  });
});
