// منطق الواجهة: تسجيل الدخول، عرض طلبات التوصيل المُسندة وتحديث حالتها،
// وتبويب «الحساب» (js/account.js) لما بين الشركة والمنصة من مال. لا إدارة
// سائقين هنا عمداً — هذه الشركة تتولى تنظيم فريقها داخلياً.

const STATUS_LABELS = {
  assigned: 'بانتظار الاستلام',
  picked_up: 'تم الاستلام',
  delivered: 'تم التسليم للزبون',
  confirmed: 'مؤكَّد من الزبون',
  refused: 'رفضه الزبون',
  failed: 'فشل التوصيل',
  cancelled: 'ملغى',
};

const DIRECTION_LABELS = {
  outbound: 'توصيل للزبون',
  return: 'إرجاع للبائع',
};

// التبويبات المعروضة أعلى القائمة وما يقابلها من قيمة status في الـ API.
// null = الكل.
const TABS = [
  { key: 'active', label: 'نشطة', statuses: ['assigned', 'picked_up', 'delivered'] },
  { key: 'assigned', label: 'بانتظار الاستلام', statuses: ['assigned'] },
  { key: 'done', label: 'مكتملة', statuses: ['confirmed', 'refused', 'failed', 'cancelled'], days: 30 },
  // ليس قائمة طلبات: يُعرض في #account-panel بدلها (js/account.js).
  { key: 'account', label: 'الحساب', account: true },
];

// إرجاع وصل للبائع حالته النهائية «delivered» نفسها — انتهى، ولا أحد
// يُنتظر ليؤكّده. لولا هذا لبقي في «نشطة» إلى الأبد بعبارة «بانتظار الزبون».
const isFinishedReturn = (o) => o.direction === 'return' && o.status === 'delivered';

// ترتيب المحافظات الثابت — يطابق core/iraq_governorates.py على الباكند، حتى
// تظهر خيارات الفلتر بترتيب معروف بدل ترتيب الظهور العشوائي في البيانات.
const GOVERNORATE_ORDER = [
  'بغداد', 'البصرة', 'نينوى', 'أربيل', 'النجف', 'كربلاء', 'كركوك', 'الأنبار',
  'بابل', 'ذي قار', 'ديالى', 'واسط', 'ميسان', 'المثنى', 'القادسية',
  'صلاح الدين', 'دهوك', 'السليمانية',
];
const UNSET_GOVERNORATE_LABEL = 'غير محدد';

const state = {
  tab: 'active',
  governorate: 'all',
  orders: [],
  loading: false,
  error: null,
  refreshTimer: null,
};

const els = {
  loginView: document.getElementById('login-view'),
  dashboardView: document.getElementById('dashboard-view'),
  loginForm: document.getElementById('login-form'),
  loginError: document.getElementById('login-error'),
  loginButton: document.getElementById('login-button'),
  accountLabel: document.getElementById('account-label'),
  logoutButton: document.getElementById('logout-button'),
  refreshButton: document.getElementById('refresh-button'),
  tabs: document.getElementById('tabs'),
  governorateFilter: document.getElementById('governorate-filter'),
  ordersList: document.getElementById('orders-list'),
  emptyState: document.getElementById('empty-state'),
  errorBanner: document.getElementById('error-banner'),
};

function fmtDateTime(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return d.toLocaleString('ar-IQ', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function fmtMoney(n) {
  const num = Number(n) || 0;
  return num.toLocaleString('ar-IQ') + ' د.ع';
}

// ٦ → «٦ أيام»، ٢ → «يومين»، ١٥ → «١٥ يوماً»
function fmtCount(n, one, two, few, many) {
  const count = Number(n) || 0;
  if (count === 1) return one;
  if (count === 2) return two;
  return `${count.toLocaleString('ar-IQ')} ${count >= 3 && count <= 10 ? few : many}`;
}
const fmtDays = (n) => fmtCount(n, 'يوم', 'يومين', 'أيام', 'يوماً');
const fmtOrders = (n) => fmtCount(n, 'طلب واحد', 'طلبان', 'طلبات', 'طلباً');

function showView(view) {
  els.loginView.classList.toggle('hidden', view !== 'login');
  els.dashboardView.classList.toggle('hidden', view !== 'dashboard');
}

function renderTabs() {
  els.tabs.innerHTML = '';
  for (const tab of TABS) {
    const btn = document.createElement('button');
    btn.className = 'tab' + (tab.key === state.tab ? ' tab--active' : '');
    btn.textContent = tab.label;
    btn.addEventListener('click', () => {
      state.tab = tab.key;
      renderTabs();
      openTab();
    });
    els.tabs.appendChild(btn);
  }
}

/** يعرض قائمة الطلبات أو الحساب حسب التبويب. */
function openTab() {
  const account = currentTab().account === true;
  Account.panel().classList.toggle('hidden', !account);
  els.ordersList.classList.toggle('hidden', account);
  els.governorateFilter.classList.toggle('hidden', account);
  if (account) {
    els.emptyState.classList.add('hidden');
    els.errorBanner.classList.add('hidden');
    Account.load();
  } else {
    loadOrders();
  }
}

function currentTab() {
  return TABS.find((t) => t.key === state.tab);
}

function failButton(id) {
  return `<button class="btn btn--ghost" data-action="mark-failed" data-id="${id}">تعذّر التوصيل</button>`;
}

function orderCardHtml(order) {
  const statusLabel = isFinishedReturn(order) ? 'أُعيد للبائع' : STATUS_LABELS[order.status] || order.status;
  const directionLabel = DIRECTION_LABELS[order.direction] || order.direction;
  const isReturn = order.direction === 'return';
  const governorateLabel = order.from_governorate || UNSET_GOVERNORATE_LABEL;

  // طلب رُفض أو أُلغي أو حُسم نزاعه بلا نقد: لا نقد فيه يُنتظر.
  const hasCash = order.cash_to_collect > 0
    && (order.cash_collected || ['assigned', 'picked_up', 'delivered'].includes(order.status));
  // أجرة على البائع: يأخذها السائق منه نقداً حين يعيد إليه البضاعة.
  const sellerOwes = isReturn ? Number(order.collect_from_seller) || 0 : 0;

  let actionHtml = '';
  if (order.status === 'assigned') {
    actionHtml = `<button class="btn btn--primary" data-action="pick-up" data-id="${order.id}">تأكيد الاستلام</button>`;
  } else if (order.status === 'picked_up' && !isReturn) {
    actionHtml = `<button class="btn btn--primary" data-action="mark-arrived" data-id="${order.id}">تأكيد الوصول للزبون</button>`
      + failButton(order.id);
  } else if (order.status === 'picked_up' && sellerOwes > 0) {
    actionHtml = `<button class="btn btn--primary" data-action="mark-arrived" data-paid="true" data-id="${order.id}">سلّمناها وأخذنا ${fmtMoney(sellerOwes)}</button>`
      + `<button class="btn btn--ghost" data-action="mark-arrived" data-paid="false" data-id="${order.id}">سلّمناها ولم يدفع</button>`;
  } else if (order.status === 'picked_up' && isReturn) {
    actionHtml = `<button class="btn btn--primary" data-action="mark-arrived" data-id="${order.id}">تأكيد التسليم للبائع</button>`;
  } else if (order.status === 'delivered' && !isReturn) {
    actionHtml = `<span class="hint">${hasCash ? 'بانتظار تأكيد الزبون داخل التطبيق واستلامه النقد' : 'بانتظار تأكيد الزبون داخل التطبيق'}</span>`;
  }

  // عند التحصيل النقدي تحتجز الشركة رسمها الصافي من المبلغ وتسلّم الباقي،
  // فعرض الإجمالي وحده يوهمها بأن كل ما تجمعه مستحق للمنصّة.
  const cashHtml = hasCash
    ? `<div class="row row--highlight"><span>${order.cash_collected ? 'كاش حُصِّل من الزبون ✓' : 'كاش سيُحصَّل من الزبون عند تأكيده الاستلام'}</span><b>${fmtMoney(order.cash_to_collect)}</b></div>`
      + `<div class="row"><span>رسم التوصيل (صافي لكم)</span><b>${fmtMoney(order.company_fee_share)}</b></div>`
      + `<div class="row"><span>يُسلَّم للمنصّة</span><b>${fmtMoney(order.cash_due_to_platform)}</b></div>`
    : '';

  // أجرة الإرجاع تُحجز لحظة ردّ مال الزبون، وتصل الشركة حين تصل البضاعة.
  const returnFeeHtml = isReturn && Number(order.company_fee_share) > 0
    ? `<div class="row"><span>${order.status === 'delivered' ? 'أجرتكم عن الإرجاع' : 'أجرتكم عن الإرجاع، تصلكم حين تسلّمون البضاعة للبائع'}</span><b>${fmtMoney(order.company_fee_share)}</b></div>`
    : '';

  const sellerOwesHtml = sellerOwes > 0
    ? `<div class="row row--highlight"><span>${order.status === 'delivered' ? 'لم يدفعه البائع بعد (سجّلوا دفعه من «الحساب»)' : 'خذوه من البائع نقداً حين تسلّمونه البضاعة'}</span><b>${fmtMoney(sellerOwes)}</b></div>`
    : '';

  const notesHtml = order.special_notes
    ? `<div class="row"><span>ملاحظات</span><b>${escapeHtml(order.special_notes)}</b></div>`
    : '';

  const failureHtml = order.failure_reason
    ? `<div class="row row--danger"><span>السبب</span><b>${escapeHtml(order.failure_reason)}</b></div>`
    : '';

  const fromMap = order.from_maps_url
    ? `<a class="map-link" href="${escapeHtml(order.from_maps_url)}" target="_blank" rel="noopener">📍 فتح الموقع</a>`
    : '';
  const toMap = order.to_maps_url
    ? `<a class="map-link" href="${escapeHtml(order.to_maps_url)}" target="_blank" rel="noopener">📍 فتح الموقع</a>`
    : '';

  return `
    <article class="card" data-order-id="${order.id}">
      <div class="card__head">
        <span class="badge badge--${order.direction}">${directionLabel}</span>
        <span class="badge badge--status-${order.status}">${statusLabel}</span>
        <span class="badge badge--gov">📍 ${escapeHtml(governorateLabel)}</span>
      </div>
      <h3 class="card__title">${escapeHtml(order.item_summary)} <span class="muted">× ${order.quantity}</span></h3>
      <div class="party">
        <div class="party__col">
          <span class="party__label">من</span>
          <b>${escapeHtml(order.from_name)}</b>
          <a href="tel:${escapeHtml(order.from_phone)}">${escapeHtml(order.from_phone)}</a>
          <span class="party__addr">${escapeHtml(order.from_address)}</span>
          ${fromMap}
        </div>
        <div class="party__arrow">←</div>
        <div class="party__col">
          <span class="party__label">إلى</span>
          <b>${escapeHtml(order.to_name)}</b>
          <a href="tel:${escapeHtml(order.to_phone)}">${escapeHtml(order.to_phone)}</a>
          <span class="party__addr">${escapeHtml(order.to_address)}</span>
          ${toMap}
        </div>
      </div>
      ${cashHtml}
      ${returnFeeHtml}
      ${sellerOwesHtml}
      ${notesHtml}
      ${failureHtml}
      <div class="card__foot">
        <span class="muted small">#${order.id} · أُسند ${fmtDateTime(order.assigned_at) || ''}</span>
        <button class="btn btn--ghost btn--copy" data-action="copy" data-id="${order.id}">📋 نسخ بيانات الطلب</button>
        ${actionHtml}
      </div>
    </article>
  `;
}

/** رحلة واحدة (نفس الزبون/العنوان) تضم عدة طلبات — رسم توصيل واحد فقط بينها.
 * انظر ReservationViewSet.send_to_delivery_batch على الباكند. */
function batchGroupHtml(orders) {
  const first = orders[0];
  const governorateLabel = first.from_governorate || UNSET_GOVERNORATE_LABEL;
  return `
    <section class="batch-group">
      <div class="batch-group__head">
        <span>🔗 رحلة مدموجة — ${orders.length} طلبات لنفس الزبون، بعنوان واحد · 📍 ${escapeHtml(governorateLabel)}</span>
        <span class="batch-group__head-right">
          <span class="muted small">أُسندت ${fmtDateTime(first.assigned_at) || ''}</span>
          <button class="btn btn--ghost btn--copy" data-action="copy-batch" data-batch="${first.batch}">📋 نسخ بيانات الرحلة</button>
        </span>
      </div>
      ${orders.map(orderCardHtml).join('')}
    </section>
  `;
}

function orderCopyText(order) {
  const lines = [
    `📦 طلب #${order.id} — ${order.item_summary} × ${order.quantity}`,
    `من: ${order.from_name} — ${order.from_phone}`,
    `العنوان: ${order.from_address}`,
    `إلى: ${order.to_name} — ${order.to_phone}`,
    `العنوان: ${order.to_address}`,
  ];
  if (order.cash_to_collect > 0) {
    lines.push(`المبلغ المطلوب تحصيله: ${fmtMoney(order.cash_to_collect)}`);
  }
  if (order.direction === 'return' && Number(order.collect_from_seller) > 0) {
    lines.push(`المبلغ المطلوب من البائع: ${fmtMoney(order.collect_from_seller)}`);
  }
  if (order.special_notes) {
    lines.push(`ملاحظات: ${order.special_notes}`);
  }
  return lines.join('\n');
}

/** رحلة مدموجة تشترك في نفس طرفَي "من"/"إلى" — نص واحد يجمع كل الأصناف
 * بدل تكرار عنوان الاستلام/التسليم لكل طلب على حدة. */
function batchCopyText(orders) {
  const first = orders[0];
  const lines = [
    `🔗 رحلة مدموجة — ${orders.length} طلبات`,
    `من: ${first.from_name} — ${first.from_phone}`,
    `العنوان: ${first.from_address}`,
    `إلى: ${first.to_name} — ${first.to_phone}`,
    `العنوان: ${first.to_address}`,
    'الأصناف:',
    ...orders.map((o) => `  • ${o.item_summary} × ${o.quantity}`),
  ];
  const totalCash = orders.reduce((sum, o) => sum + (Number(o.cash_to_collect) || 0), 0);
  if (totalCash > 0) {
    const totalDue = orders.reduce((sum, o) => sum + (Number(o.cash_due_to_platform) || 0), 0);
    lines.push(`إجمالي المبلغ المطلوب تحصيله: ${fmtMoney(totalCash)}`);
    lines.push(`منه يُسلَّم للمنصّة: ${fmtMoney(totalDue)}`);
  }
  return lines.join('\n');
}

/** ينسخ للحافظة عبر Clipboard API، مع بديل قديم (execCommand) للحالات التي
 * لا يتوفر فيها (سياق غير آمن مثلاً) بدل ما يفشل الزر بصمت. */
async function copyToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  document.execCommand('copy');
  document.body.removeChild(textarea);
}

function flashCopied(btn) {
  const original = btn.textContent;
  btn.textContent = '✓ تم النسخ';
  btn.disabled = true;
  setTimeout(() => {
    btn.textContent = original;
    btn.disabled = false;
  }, 1500);
}

async function handleCopy(btn, text) {
  try {
    await copyToClipboard(text);
    flashCopied(btn);
  } catch (e) {
    state.error = 'تعذّر النسخ للحافظة';
    renderOrders();
  }
}

function escapeHtml(str) {
  if (str == null) return '';
  return String(str)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

/** يبني خيارات فلتر المحافظة من المحافظات الموجودة فعلاً في state.orders —
 * فقط ما له طلبات يظهر كخيار. يحافظ على الاختيار الحالي إن ظل صالحاً، وإلا
 * يرجعه لـ "كل المحافظات" بدل ما يعلّق على خيار بلا نتائج بصمت. */
function renderGovernorateFilter() {
  const present = new Set(state.orders.map((o) => o.from_governorate || UNSET_GOVERNORATE_LABEL));
  const options = GOVERNORATE_ORDER.filter((g) => present.has(g));
  if (present.has(UNSET_GOVERNORATE_LABEL)) options.push(UNSET_GOVERNORATE_LABEL);

  if (state.governorate !== 'all' && !options.includes(state.governorate)) {
    state.governorate = 'all';
  }

  els.governorateFilter.innerHTML = [
    `<option value="all">كل المحافظات</option>`,
    ...options.map((g) => `<option value="${escapeHtml(g)}">${escapeHtml(g)}</option>`),
  ].join('');
  els.governorateFilter.value = state.governorate;
}

function renderOrders() {
  els.errorBanner.classList.toggle('hidden', !state.error);
  els.errorBanner.textContent = state.error || '';

  renderGovernorateFilter();

  if (state.loading && state.orders.length === 0) {
    els.ordersList.innerHTML = '<p class="muted">جارِ التحميل…</p>';
    els.emptyState.classList.add('hidden');
    return;
  }

  const visibleOrders =
    state.governorate === 'all'
      ? state.orders
      : state.orders.filter((o) => (o.from_governorate || UNSET_GOVERNORATE_LABEL) === state.governorate);

  if (visibleOrders.length === 0) {
    els.ordersList.innerHTML = '';
    els.emptyState.textContent =
      state.orders.length === 0
        ? 'لا توجد طلبات في هذا القسم حالياً.'
        : 'لا توجد طلبات من هذه المحافظة في هذا القسم.';
    els.emptyState.classList.remove('hidden');
    return;
  }

  els.emptyState.classList.add('hidden');

  // visibleOrders هي أصلاً مرتّبة حسب الأحدث — نمر عليها بنفس الترتيب، ونعرض
  // كل دفعة مدموجة (نفس batch) مرة واحدة فقط، في موضع أول ظهور لها.
  const ordersByBatch = new Map();
  for (const order of visibleOrders) {
    if (order.batch == null) continue;
    if (!ordersByBatch.has(order.batch)) ordersByBatch.set(order.batch, []);
    ordersByBatch.get(order.batch).push(order);
  }

  const renderedBatches = new Set();
  const html = [];
  for (const order of visibleOrders) {
    if (order.batch != null) {
      if (renderedBatches.has(order.batch)) continue;
      renderedBatches.add(order.batch);
      html.push(batchGroupHtml(ordersByBatch.get(order.batch)));
    } else {
      html.push(orderCardHtml(order));
    }
  }
  els.ordersList.innerHTML = html.join('');
}

/** إذا فقدنا الجلسة (رفض تجديد التوكن) نعيد المستخدم لشاشة الدخول فوراً
 * بدل ترك لوحة تحكم معطوبة تعرض خطأً دائماً. */
function bounceToLoginIfSessionLost() {
  if (!Auth.isLoggedIn()) {
    stopAutoRefresh();
    showView('login');
    return true;
  }
  return false;
}

/** كل صفحات حالة واحدة — لا أولاها وحدها. [extra] معامل إضافي للـ API. */
async function loadAllWithStatus(status, days, extra = '') {
  const all = [];
  for (let page = 1; ; page++) {
    const r = await apiFetchJson(`/delivery-orders/?status=${status}&page_size=100&page=${page}${days ? `&days=${days}` : ''}${extra}`);
    all.push(...(r.results || r || []));
    if (!r.next) return all;
  }
}

async function loadOrders() {
  state.loading = true;
  state.error = null;
  renderOrders();
  try {
    const tab = currentTab();
    if (tab.account) return;
    // فلترة الحالة تتم بجلب كل حالة على حدة ودمجها، لأن الـ API يقبل قيمة
    // واحدة لكل معامل status — التبويبات تحتاج أكثر من حالة أحياناً.
    const requests = tab.statuses.map((s) => loadAllWithStatus(s, tab.days));
    // الإرجاعات المنتهية تُعرض مع المكتملة، لا مع النشطة.
    if (tab.days) requests.push(loadAllWithStatus('delivered', tab.days, '&direction=return'));
    const results = await Promise.all(requests);
    const merged = results.flat().filter((o) => (tab.days ? true : !isFinishedReturn(o)));
    merged.sort((a, b) => new Date(b.assigned_at) - new Date(a.assigned_at));
    state.orders = merged;
  } catch (e) {
    if (bounceToLoginIfSessionLost()) return;
    state.error = e.message || 'فشل تحميل الطلبات';
  } finally {
    state.loading = false;
    renderOrders();
  }
}

/** ماذا يحدث عند الضغط — يُسأل قبله، فلا تتحرّك أموال بضغطة خاطئة. */
function confirmText(action, order, sellerPaid) {
  const isReturn = order && order.direction === 'return';
  if (action === 'pick-up' && isReturn) {
    return 'تأكيد أنكم استلمتم البضاعة من الزبون لإعادتها للبائع؟ التأكيد يبدأ إرجاع مال الزبون.';
  }
  if (action === 'pick-up') return 'تأكيد أنكم استلمتم الطلب من البائع؟';
  if (action === 'mark-arrived' && isReturn) {
    if (sellerPaid === undefined) return 'تأكيد أنكم سلّمتم البضاعة للبائع؟';
    return sellerPaid
      ? `تأكيد أنكم سلّمتم البضاعة للبائع وأخذتم منه ${fmtMoney(order.collect_from_seller)} نقداً؟`
      : `تأكيد أنكم سلّمتم البضاعة للبائع ولم يدفع ${fmtMoney(order.collect_from_seller)}؟ تُؤخذ لكم من محفظته.`;
  }
  if (action === 'mark-arrived') {
    const cash = order && Number(order.cash_to_collect) > 0
      ? ` وأنكم أخذتم ${fmtMoney(order.cash_to_collect)} نقداً` : '';
    return `تأكيد أن الطلب وصل للزبون${cash}؟`;
  }
  return null;
}

async function handleAction(action, id, sellerPaid) {
  const order = state.orders.find((o) => String(o.id) === String(id));
  const question = confirmText(action, order, sellerPaid);
  if (question && !window.confirm(question)) { renderOrders(); return; }
  let body;
  if (action === 'mark-failed') {
    const reason = (window.prompt('ما سبب تعذّر التوصيل؟ (الزبون غائب، العنوان خطأ...)') || '').trim();
    if (!reason) { renderOrders(); return; }
    body = JSON.stringify({ reason });
  }
  if (sellerPaid !== undefined) {
    body = JSON.stringify({ seller_paid: sellerPaid, ...(sellerPaid ? { collected: order.collect_from_seller } : {}) });
  }
  try {
    await apiFetchJson(`/delivery-orders/${id}/${action}/`, { method: 'POST', body });
    await loadOrders();
  } catch (e) {
    if (bounceToLoginIfSessionLost()) return;
    // ما على البائع تغيّر منذ حُمّلت القائمة: يُعاد تحميلها ليظهر المبلغ وزرّاه.
    if (e.code === 'seller_owes') await loadOrders();
    state.error = e.message || 'فشل تنفيذ الإجراء';
    renderOrders();
  }
}

function startAutoRefresh() {
  stopAutoRefresh();
  // المكتملة لا تتغيّر وحدها، ونافذة مخفيّة لا يقرأها أحد.
  state.refreshTimer = setInterval(() => {
    if (document.hidden || currentTab().days || currentTab().account) return;
    loadOrders();
  }, 30000);
}

function stopAutoRefresh() {
  if (state.refreshTimer) clearInterval(state.refreshTimer);
  state.refreshTimer = null;
}

/** يدخل البوابة بعد أن يتأكّد أن الحساب لشركة توصيل تعمل: موظف المنصة كان
 * يرى هنا طلبات كل الشركات، والزبون طلباته. */
async function enterDashboard() {
  try {
    await Account.loadMe();
  } catch (e) {
    if (ACCOUNT_REFUSED_CODES.includes(e.code)) {
      Auth.logout();
      throw e;
    }
    // عطل عابر: الطلبات تُحمَّل، و«الحساب» يعرض الخطأ حين يُفتح.
    if (!Auth.isLoggedIn()) throw e;
  }
  els.accountLabel.textContent = Account.me ? Account.me.company.name : Auth.getTokens()?.username || '';
  showView('dashboard');
  renderTabs();
  openTab();
  startAutoRefresh();
}

function showLoginError(message) {
  els.loginError.textContent = message;
  els.loginError.classList.remove('hidden');
}

// ── الأحداث ──────────────────────────────────────────────────────────────

els.loginForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  els.loginError.classList.add('hidden');
  els.loginButton.disabled = true;
  els.loginButton.textContent = 'جارِ الدخول…';
  try {
    const username = document.getElementById('username').value.trim();
    const password = document.getElementById('password').value;
    await Auth.login(username, password);
    await enterDashboard();
  } catch (err) {
    showLoginError(err.message || 'فشل تسجيل الدخول');
  } finally {
    els.loginButton.disabled = false;
    els.loginButton.textContent = 'دخول';
  }
});

els.logoutButton.addEventListener('click', () => {
  Auth.logout();
  stopAutoRefresh();
  showView('login');
});

els.refreshButton.addEventListener('click', openTab);

els.governorateFilter.addEventListener('change', () => {
  state.governorate = els.governorateFilter.value;
  renderOrders();
});

els.ordersList.addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-action]');
  if (!btn) return;

  if (btn.dataset.action === 'copy') {
    const order = state.orders.find((o) => String(o.id) === btn.dataset.id);
    if (order) handleCopy(btn, orderCopyText(order));
    return;
  }
  if (btn.dataset.action === 'copy-batch') {
    const batchId = btn.dataset.batch;
    const orders = state.orders.filter((o) => String(o.batch) === batchId);
    if (orders.length) handleCopy(btn, batchCopyText(orders));
    return;
  }

  btn.disabled = true;
  const { paid } = btn.dataset;
  handleAction(btn.dataset.action, btn.dataset.id, paid === undefined ? undefined : paid === 'true');
});

// ── نقطة الانطلاق ─────────────────────────────────────────────────────────

Account.bind();
if (Auth.isLoggedIn()) {
  enterDashboard().catch((e) => {
    showView('login');
    showLoginError(e.message || 'انتهت الجلسة — سجّل الدخول');
  });
} else {
  showView('login');
}
