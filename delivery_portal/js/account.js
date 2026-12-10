// تبويب «الحساب»: ما على الشركة للمنصة وما لها، تسويات تنتظر تأكيدها،
// وكشف الحساب. الأرقام كلها من الخادم (core/money/couriers.py) — لا يُجمع
// شيء هنا، حتى لا يختلف رقم البوابة عن رقم لوحة الإدارة.

/** يُرفع حين يكون الحساب ليس لشركة توصيل، أو شركته موقوفة: يُخرَج من
 * البوابة برسالة الخادم بدل أن يرى طلبات لا يستطيع تحديثها. */
const ACCOUNT_REFUSED_CODES = ['not_delivery_company', 'company_inactive'];

const Account = {
  me: null,
  unsettled: { orders: [], in_hand: [] },
  settlements: [],
  // أجور على بائعين، يأخذها السائق منهم نقداً (core/money/dues.py).
  dues: [],
  statement: null,
  range: null,
  loading: false,
  error: null,
  // التسوية التي يكتب المستخدم سبب اعتراضه عليها الآن.
  disputing: null,

  panel() {
    return document.getElementById('account-panel');
  },

  /** يقرأ بيانات الشركة. يعيد null إن لم يكن هذا الحساب يعمل في البوابة. */
  async loadMe() {
    const response = await apiFetchJson('/delivery-company/me/');
    this.me = response.data;
    return this.me;
  },

  defaultRange() {
    const to = new Date();
    const from = new Date(to);
    from.setDate(from.getDate() - 30);
    const iso = (d) => {
      const local = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
      return local.toISOString().slice(0, 10);
    };
    return { from: iso(from), to: iso(to) };
  },

  async load() {
    if (!this.range) this.range = this.defaultRange();
    this.loading = true;
    this.error = null;
    this.render();
    try {
      const [, unsettled, settlements, dues, statement] = await Promise.all([
        this.loadMe(),
        apiFetchJson('/delivery-company/unsettled/'),
        apiFetchJson('/delivery-company/settlements/'),
        apiFetchJson('/delivery-company/dues/'),
        this.fetchStatement(),
      ]);
      this.unsettled = unsettled.data;
      this.settlements = settlements.data;
      this.dues = dues.data;
      this.statement = statement;
    } catch (e) {
      if (bounceToLoginIfSessionLost()) return;
      this.error = e.message || 'فشل تحميل الحساب';
    } finally {
      this.loading = false;
      this.render();
    }
  },

  async fetchStatement() {
    const { from, to } = this.range;
    const r = await apiFetchJson(`/delivery-company/statement/?from=${from}&to=${to}`);
    return r.data;
  },

  async acknowledge(id, confirmed, note) {
    try {
      await apiFetchJson(`/delivery-company/settlements/${id}/ack/`, {
        method: 'POST',
        body: JSON.stringify({ confirmed, note: note || '' }),
      });
      this.disputing = null;
      await this.load();
    } catch (e) {
      if (bounceToLoginIfSessionLost()) return;
      this.error = e.message || 'تعذّر الإرسال';
      this.render();
    }
  },

  async dueCollected(due) {
    try {
      await apiFetchJson(`/delivery-company/dues/${due.id}/collected/`, {
        method: 'POST',
        body: JSON.stringify({ collected: due.left }),
      });
      await this.load();
    } catch (e) {
      if (bounceToLoginIfSessionLost()) return;
      await this.load();
      this.error = e.message || 'تعذّر الإرسال';
      this.render();
    }
  },

  // ── العرض ─────────────────────────────────────────────────────────────

  render() {
    const panel = this.panel();
    if (!panel) return;
    const errorHtml = this.error ? `<div class="notice notice--danger">${escapeHtml(this.error)}</div>` : '';
    if (!this.me) {
      panel.innerHTML = errorHtml || '<p class="muted">جارِ التحميل…</p>';
      return;
    }
    panel.innerHTML = `
      ${errorHtml}
      ${this.cardsHtml()}
      ${this.agingHtml()}
      ${this.waitingHtml()}
      ${this.duesHtml()}
      ${this.ordersHtml()}
      ${this.statementHtml()}
      ${this.historyHtml()}
    `;
  },

  cardsHtml() {
    const me = this.me;
    const net = Number(me.net);
    const netWord = net > 0 ? 'للشركة' : net < 0 ? 'على الشركة' : 'متعادل';
    const age = me.oldest_days != null && Number(me.debt) > 0
      ? `<span class="small">${Number(me.oldest_days) ? `أقدم نقد لم يُسلَّم منذ ${fmtDays(me.oldest_days)}` : 'كلّه من اليوم'}</span>` : '';
    const today = me.today || {};
    return `
      <section class="money-cards">
        <div class="money-card ${me.over_limit ? 'money-card--danger' : ''}">
          <span class="money-card__label">${Number(me.debt) < 0 ? 'سلّمتم مقدّماً' : 'عليكم للمنصة'}</span>
          <b class="money-card__value">${fmtMoney(Math.abs(Number(me.debt)))}</b>
          ${age}
          ${me.over_limit ? '<span class="small">تجاوز حدّ النقد المسموح — سلّموه قريباً</span>' : ''}
        </div>
        <div class="money-card">
          <span class="money-card__label">نقد معكم لم يؤكده الزبون</span>
          <b class="money-card__value">${fmtMoney(me.cash_in_hand)}</b>
          <span class="small">يُضاف إلى ما عليكم حين يؤكّد الزبون الاستلام</span>
        </div>
        <div class="money-card">
          <span class="money-card__label">لكم عند المنصة</span>
          <b class="money-card__value">${fmtMoney(me.wallet_available)}</b>
          <span class="small">أجور لم تأخذوها نقداً</span>
        </div>
        <div class="money-card">
          <span class="money-card__label">الصافي (${netWord})</span>
          <b class="money-card__value">${fmtMoney(Math.abs(net))}</b>
        </div>
      </section>
      <p class="muted small">اليوم: استُلم ${Number(today.picked_up || 0).toLocaleString('ar-IQ')} ·
        سُلّم ${Number(today.delivered || 0).toLocaleString('ar-IQ')} ·
        تعذّر ${Number(today.failed || 0).toLocaleString('ar-IQ')} ·
        نقد حُصِّل ${fmtMoney(today.cash_collected)}</p>
      ${this.termsHtml()}
    `;
  },

  /** ما للشركة عن رحلة لم تأتِ ببيعة، كما اتُّفق عليه في لوحة الإدارة. */
  termsHtml() {
    const terms = this.me.company.terms;
    if (!terms) return '';
    return `<p class="muted small">طلب رفضه الزبون بلا سبب: ${escapeHtml(terms.refused)}.<br>
      نزاع قرّرت الإدارة فيه إعادة البضاعة إلى البائع: ${escapeHtml(terms.returned)}.
      ${terms.seller ? `<br>${escapeHtml(terms.seller)}.` : ''}</p>`;
  },

  duesHtml() {
    if (!this.dues.length) return '';
    const total = this.dues.reduce((s, d) => s + (Number(d.left) || 0), 0);
    return `
      <section class="panel">
        <h2>أجور لكم على البائعين <span class="muted small">— ${fmtMoney(total)}</span></h2>
        <p class="muted small">يأخذها السائق منهم نقداً حين يعيد إليهم البضاعة. ومن لم يدفع وصلتكم من محفظته، أو من أول شحن أو بيعة له. ليست على الشورجة.</p>
        <div class="table-wrap"><table class="table">
          <thead><tr><th>الطلب</th><th>عن ماذا</th><th>البائع</th><th>المبلغ</th><th></th></tr></thead>
          <tbody>${this.dues.map((d) => `
            <tr><td>#${d.order}</td><td>${escapeHtml(d.trip)}<br><span class="muted small">${escapeHtml(d.item)}</span></td>
              <td>${escapeHtml(d.seller)}${d.phone ? `<br><a class="small" dir="ltr" href="tel:${escapeHtml(d.phone)}">${escapeHtml(d.phone)}</a>` : ''}</td>
              <td><b>${fmtMoney(d.left)}</b></td>
              <td>${d.with_seller
                ? `<button class="btn btn--ghost" data-account-action="due-collected" data-id="${d.id}">أخذناها نقداً</button>`
                : '<span class="muted small">تؤخذ حين تسلّمونه البضاعة</span>'}</td></tr>`).join('')}
          </tbody></table></div>
      </section>
    `;
  },

  agingHtml() {
    const buckets = (this.me.aging || []).filter((b) => b.count > 0);
    if (!buckets.length) return '';
    return `
      <section class="aging">
        ${buckets.map((b) => `
          <div class="aging__cell"><span class="small">${escapeHtml(b.label)}</span>
            <b>${fmtMoney(b.amount)}</b><span class="small">${fmtOrders(b.count)}</span></div>
        `).join('')}
      </section>
    `;
  },

  waitingHtml() {
    const waiting = this.settlements.filter((e) => e.status === 'applied' && !e.company_ack && !e.auto);
    if (!waiting.length) return '';
    return `
      <section class="panel">
        <h2>تسويات بانتظار تأكيدكم</h2>
        ${waiting.map((e) => this.entryHtml(e, true)).join('')}
      </section>
    `;
  },

  entryHtml(entry, withActions) {
    const ack = { confirmed: 'أكّدتموها', disputed: 'اعترضتم عليها', resolved: 'عالجت الإدارة اعتراضكم' }[entry.company_ack] || '';
    const details = [
      entry.method_label,
      entry.reference ? `رقم ${entry.reference}` : '',
      entry.orders_count ? fmtOrders(entry.orders_count) : '',
      fmtDateTime(entry.applied_at || entry.created_at),
    ].filter(Boolean).join(' · ');
    const disputing = this.disputing === entry.id;
    return `
      <div class="entry">
        <div class="row"><span>${escapeHtml(entry.kind_label)}</span><b>${fmtMoney(entry.amount)}</b></div>
        <p class="muted small">${escapeHtml(details)}${entry.status === 'pending' ? ' · بانتظار موافقة الإدارة' : ''}</p>
        ${entry.notes ? `<p class="small">${escapeHtml(entry.notes)}</p>` : ''}
        ${ack ? `<p class="small">${ack}${entry.company_note ? `: ${escapeHtml(entry.company_note)}` : ''}</p>` : ''}
        ${withActions ? `
          <div class="entry__actions">
            <button class="btn btn--primary" data-account-action="confirm" data-id="${entry.id}">أؤكّد</button>
            <button class="btn btn--ghost" data-account-action="dispute" data-id="${entry.id}">أعترض</button>
          </div>
          ${disputing ? `
            <form class="entry__dispute" data-account-form="dispute" data-id="${entry.id}">
              <label for="dispute-note-${entry.id}">ما الذي لا يطابق حسابكم؟</label>
              <textarea id="dispute-note-${entry.id}" name="note" rows="2" required></textarea>
              <button type="submit" class="btn btn--primary">إرسال الاعتراض</button>
              <button type="button" class="btn btn--ghost" data-account-action="cancel-dispute">إلغاء</button>
            </form>` : ''}
        ` : ''}
      </div>
    `;
  },

  ordersHtml() {
    const { orders, in_hand: inHand } = this.unsettled;
    const left = (o) => Number(o.still_owed ?? o.cash_due_to_platform) || 0;
    const sum = (list) => list.reduce((s, o) => s + left(o), 0);
    const rows = (list, when) => list.map((o) => `
      <tr><td>#${o.id}</td><td>${escapeHtml(o.item_summary)}</td><td><b>${fmtMoney(left(o))}</b>${Number(o.paid_part) ? `<br><span class="muted small">من ${fmtMoney(o.cash_due_to_platform)}</span>` : ''}</td>
        <td>${Number(o.age_days).toLocaleString('ar-IQ')}</td><td>${escapeHtml(o.to_name)}</td>
        <td>${fmtDateTime(o[when]) || ''}</td></tr>`).join('');
    const table = (title, list, when, whenLabel) => list.length ? `
      <section class="panel">
        <h2>${title} <span class="muted small">— ${fmtMoney(sum(list))}</span></h2>
        <div class="table-wrap"><table class="table">
          <thead><tr><th>الطلب</th><th>المنتج</th><th>للمنصة</th><th>العمر (يوم)</th><th>الزبون</th><th>${whenLabel}</th></tr></thead>
          <tbody>${rows(list, when)}</tbody></table></div>
      </section>` : '';
    return table('طلبات لم تُسلَّم نقودها', orders, 'cash_collected_at', 'أكّده الزبون')
      + table('نقد معكم بانتظار تأكيد الزبون', inHand, 'delivered_at', 'وصل للزبون');
  },

  statementHtml() {
    const s = this.statement;
    const rows = s ? s.rows.map((r) => `
      <tr><td>${fmtDateTime(r.when) || ''}</td><td>${escapeHtml(r.label)}</td>
        <td>${Number(r.debit) ? fmtMoney(r.debit) : ''}</td><td>${Number(r.credit) ? fmtMoney(r.credit) : ''}</td>
        <td>${fmtMoney(r.balance)}</td></tr>`).join('') : '';
    return `
      <section class="panel panel--statement">
        <div class="statement__bar">
          <h2>كشف الحساب</h2>
          <form class="statement__range" data-account-form="range">
            <label>من <input type="date" name="from" value="${this.range.from}" required></label>
            <label>إلى <input type="date" name="to" value="${this.range.to}" required></label>
            <button type="submit" class="btn btn--ghost">عرض</button>
            <button type="button" class="btn btn--ghost" data-account-action="print">طباعة</button>
          </form>
        </div>
        ${s ? `
          <div class="table-wrap"><table class="table">
            <thead><tr><th>التاريخ</th><th>البيان</th><th>عليكم</th><th>سلّمتم أو خُصم</th><th>الرصيد</th></tr></thead>
            <tbody>
              <tr class="table__total"><td></td><td>رصيد أول المدة</td><td></td><td></td><td>${fmtMoney(s.opening)}</td></tr>
              ${rows}
              <tr class="table__total"><td></td><td>رصيد آخر المدة</td><td></td><td></td><td>${fmtMoney(s.closing)}</td></tr>
            </tbody></table></div>` : ''}
      </section>
    `;
  },

  historyHtml() {
    const done = this.settlements.filter((e) => e.company_ack || e.status === 'pending');
    if (!done.length) return '';
    return `
      <section class="panel">
        <h2>سجل التسويات</h2>
        ${done.map((e) => this.entryHtml(e, false)).join('')}
      </section>
    `;
  },

  bind() {
    const panel = this.panel();
    panel.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-account-action]');
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const action = btn.dataset.accountAction;
      if (action === 'confirm') {
        const entry = this.settlements.find((x) => x.id === id);
        if (!entry || !window.confirm(`تأكيد «${entry.kind_label}» بمبلغ ${fmtMoney(entry.amount)}؟`)) return;
        btn.disabled = true;
        this.acknowledge(id, true);
      } else if (action === 'due-collected') {
        const due = this.dues.find((x) => x.id === id);
        if (!due || !window.confirm(`تأكيد أنكم أخذتم ${fmtMoney(due.left)} نقداً من ${due.seller}؟`)) return;
        btn.disabled = true;
        this.dueCollected(due);
      } else if (action === 'dispute') {
        this.disputing = id;
        this.render();
      } else if (action === 'cancel-dispute') {
        this.disputing = null;
        this.render();
      } else if (action === 'print') {
        window.print();
      }
    });
    panel.addEventListener('submit', async (e) => {
      const form = e.target.closest('form[data-account-form]');
      if (!form) return;
      e.preventDefault();
      if (form.dataset.accountForm === 'dispute') {
        const note = form.elements.note.value.trim();
        if (note) this.acknowledge(Number(form.dataset.id), false, note);
        return;
      }
      this.range = { from: form.elements.from.value, to: form.elements.to.value };
      try {
        this.statement = await this.fetchStatement();
        this.error = null;
      } catch (err) {
        if (bounceToLoginIfSessionLost()) return;
        this.error = err.message || 'فشل تحميل الكشف';
      }
      this.render();
    });
  },
};
