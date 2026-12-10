"""«من فعل ماذا»: سجل التدقيق جملاً عربية تُقرأ.

سجل django-auditlog يحفظ لكل تغيير: من، ومتى، وأي صف، وقيم الحقول قبل وبعد
بأسمائها البرمجية ورموزها المخزّنة. هذا الملف يحوّل السطر إلى جملة يفهمها
المدير: «وافق أحمد على سحب 250,000 د.ع لـ متجر النور · السبب: …».

جملٌ خاصة للأفعال التي تحرّك مالاً أو تمسّ حساباً، وجملة عامة لكل ما سواها
تذكر الحقول التي تغيّرت بأسمائها العربية. الصفحة (views.audit_view) وقسم
السجل في صفحة الشخص (core/people/profile.py) يقرآن من هنا.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.urls import NoReverseMatch, reverse

VERBS = {0: 'أنشأ', 1: 'عدّل', 2: 'حذف', 3: 'اطّلع على'}
CATEGORIES = {
    'money': ('المال', ('withdrawalrequest', 'walletcorrection', 'transferbatch', 'moneysnapshot',
                        'wallet', 'depositrequest', 'transaction', 'installmentplan',
                        'storecoupon', 'cashsettlement', 'tripdue', 'withdrawalfee')),
    'people': ('الناس والمتاجر', ('user', 'storebadge', 'userstore', 'report', 'staffnote')),
    'orders': ('الطلبات والنزاعات', ('dispute', 'reservation', 'deliveryorder')),
    'delivery': ('شركات التوصيل', ('deliverycompany', 'deliveryrate', 'cashsettlement',
                                     'deliverytransfer', 'dispatchsettings')),
}


def _iqd(value):
    try:
        return '{:,.0f} د.ع'.format(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError):
        return str(value)


def _name(user):
    if user is None:
        return 'النظام'
    full = f'{user.first_name} {user.last_name}'.strip()
    return full or user.username


def _pair(changes, field):
    pair = changes.get(field)
    return (pair[0], pair[1]) if pair and len(pair) == 2 else (None, None)


def _added_text(changes, field):
    """What was appended to a notes field: the reason a service wrote."""
    old, new = _pair(changes, field)
    if not new or new == 'None':
        return ''
    old = '' if old in (None, 'None') else old
    return (new[len(old):] if new.startswith(old) else new).strip()


PLAIN = {None: 'فارغ', '': 'فارغ', 'None': 'فارغ', 'True': 'نعم', 'False': 'لا'}


def _label(model, field, value):
    plain = PLAIN.get(value, value) if isinstance(value, (str, type(None))) else value
    try:
        return dict(model._meta.get_field(field).flatchoices).get(value, plain)
    except Exception:
        return plain


def _generic(entry, model, obj_label):
    verb = VERBS.get(entry.action, 'عدّل')
    table = model._meta.verbose_name if model else ''
    text = f'{verb} {{who}} {table} «{obj_label}»'
    changes = entry.changes_dict or {}
    if entry.action == 1 and changes and model is not None:
        parts = []
        for field, pair in list(changes.items())[:4]:
            try:
                title = model._meta.get_field(field).verbose_name
            except Exception:
                title = field
            if len(pair) == 2:
                old, new = (_label(model, field, v) for v in pair)
                parts.append(f'{title}: {old} ← {new}')
        if parts:
            text += ' — ' + '، '.join(parts)
    return text, ''


# ---------------------------------------------------------------- per table

def _withdrawal(entry, obj, changes):
    if obj is None:
        return None
    what = f'سحب {_iqd(obj.amount)} لـ {_name(obj.user)}'
    old, new = _pair(changes, 'status')
    if new == 'approved':
        return f'وافق {{who}} على {what} وحوّله', obj.admin_notes or obj.risk_note
    if new == 'rejected':
        return f'رفض {{who}} {what}', obj.admin_notes
    if new == 'cancelled':
        return f'ألغى صاحبه {what}', ''
    if 'batch' in changes:
        _o, batch = _pair(changes, 'batch')
        if batch and batch != 'None':
            return f'أضاف {{who}} {what} إلى قائمة التحويل', obj.risk_note
        return f'أخرج {{who}} {what} من قائمة التحويل', ''
    if 'first_approved_by' in changes:
        return f'أعطى {{who}} موافقة أولى على {what}', ''
    if entry.action == 0:
        return f'طلب {_name(obj.user)} سحب {_iqd(obj.amount)}', ''
    return None


def _correction(entry, obj, changes):
    if obj is None:
        return None
    way = 'إضافة' if obj.direction == 'credit' else 'خصم'
    where = 'إلى محفظة' if obj.direction == 'credit' else 'من محفظة'
    what = f'قيد تصحيح ({way} {_iqd(obj.amount)} {where} {_name(obj.user)})'
    if entry.action == 0:
        return f'كتب {{who}} {what}', obj.reason
    _old, new = _pair(changes, 'status')
    if new == 'applied':
        return f'نفّذ {{who}} {what}', obj.decision_note or obj.reason
    if new == 'rejected':
        return f'رفض {{who}} {what}', obj.decision_note
    return None


def _batch(entry, obj, changes):
    if obj is None:
        return None
    _old, new = _pair(changes, 'status')
    if entry.action == 0:
        return f'أنشأ {{who}} قائمة التحويل #{obj.pk}', ''
    if new == 'paid':
        total = sum((w.net for w in obj.withdrawals.all()), Decimal('0'))
        return (f'علّم {{who}} قائمة التحويل #{obj.pk} محوَّلة ({_iqd(total)})',
                f'رقم عملية البنك {obj.bank_reference}، وعمولة كي كارد {_iqd(obj.bank_fee or 0)}')
    if new == 'cancelled':
        return f'ألغى {{who}} قائمة التحويل #{obj.pk}', ''
    return None


def _snapshot(entry, obj, changes):
    if obj is None:
        return None
    if entry.action == 0 and obj.kind == 'bank' and obj.actual is not None:
        return (f'طابق {{who}} الحساب مع البنك: الفعلي {_iqd(obj.actual)}، والمتوقّع {_iqd(obj.expected)}'
                f' (الفرق {_iqd(obj.difference)})'), ''
    if 'explanation' in changes and obj.explanation:
        return f'فسّر {{who}} فرق مطابقة {obj.day:%Y-%m-%d}', obj.explanation
    return None


def _user(entry, obj, changes):
    label = _name(obj) if obj is not None else entry.object_repr
    old, new = _pair(changes, 'is_active')
    if new in ('False', 'false', '0'):
        return f'أوقف {{who}} حساب {label}', _added_text(changes, 'admin_notes')
    if new in ('True', 'true', '1') and old not in (None, 'None'):
        return f'أعاد {{who}} تفعيل حساب {label}', ''
    _o, staff = _pair(changes, 'is_staff')
    if staff in ('True', 'true', '1'):
        return f'جعل {{who}} {label} موظفاً في اللوحة', ''
    if staff in ('False', 'false', '0') and _o in ('True', 'true', '1'):
        return f'أخرج {{who}} {label} من موظفي اللوحة', ''
    return None


def _badge(entry, obj, changes):
    if obj is None:
        return None
    kind = obj.get_kind_display()
    store = obj.store.name if obj.store_id else ''
    if entry.action == 0:
        return f'منح {{who}} متجر «{store}» شارة «{kind}»', getattr(obj, 'note', '')
    if 'revoked_at' in changes and obj.revoked_at:
        return f'سحب {{who}} شارة «{kind}» من متجر «{store}»', getattr(obj, 'note', '')
    return None


def _dispute(entry, obj, changes):
    if obj is None:
        return None
    _old, new = _pair(changes, 'status')
    if new in ('resolved', 'closed'):
        action = obj.get_resolution_action_display() if getattr(obj, 'resolution_action', '') else ''
        text = f'حسم {{who}} النزاع «{obj.title}»' + (f': {action}' if action else '')
        return text, getattr(obj, 'resolution', '') or ''
    return None


def _coupon(entry, obj, changes):
    """A coupon is money when the platform pays it: who created one, put a
    store's coupon on the platform, changed its value, or stopped one."""
    if obj is None:
        return None
    store = obj.store.name if obj.store_id else ''
    if entry.action == 0 and obj.platform_funded:
        return (f'أنشأ {{who}} كوبوناً تدفعه الشورجة لمتجر «{store}»: {obj.code} بـ '
                f'{_iqd(obj.amount)} لـ {obj.max_uses} زبوناً'), obj.description
    _old, funded = _pair(changes, 'platform_funded')
    if funded in ('True', 'true', '1'):
        return f'جعل {{who}} كوبون {obj.code} في متجر «{store}» على حساب الشورجة', ''
    _old, active = _pair(changes, 'is_active')
    if active in ('False', 'false', '0'):
        return f'أوقف {{who}} كوبون {obj.code} في متجر «{store}»', ''
    if 'amount' in changes:
        old, new = _pair(changes, 'amount')
        return f'غيّر {{who}} قيمة كوبون {obj.code} في متجر «{store}» من {_iqd(old)} إلى {_iqd(new)}', ''
    return None


def _courier(entry, obj, changes):
    if obj is None:
        return None
    what = f'{obj.get_kind_display()} ({_iqd(obj.amount)}) لشركة «{obj.company.name}»'
    if entry.action == 0 and obj.kind in obj.AUTO_KINDS:
        return f'أضاف النظام {what}', obj.reference
    if entry.action == 0:
        return f'سجّل {{who}} {what}', obj.notes
    _old, status = _pair(changes, 'status')
    if status == 'applied':
        return f'أكّد {{who}} {what}', obj.decision_note
    if status == 'rejected':
        return f'رفض {{who}} {what}', obj.decision_note
    _old, ack = _pair(changes, 'company_ack')
    if ack == 'disputed':
        return f'اعترضت شركة «{obj.company.name}» على {what}', obj.company_note
    if ack == 'resolved':
        return f'عالج {{who}} اعتراضاً على {what}', obj.decision_note
    return None


def _withdrawal_fee(entry, obj, changes):
    if obj is None:
        return None
    if entry.action == 0:
        return 'بدأ النظام بلا عمولة على السحب', ''
    said = []
    for field, name, unit in (('fixed', 'المبلغ الثابت', ' د.ع'), ('percent', 'النسبة', '%')):
        if field in changes:
            old, new = (f'{Decimal(v).normalize():,f}{unit}' for v in _pair(changes, field))
            said.append(f'{name} {old} ← {new}')
    return ('غيّر {who} عمولة كي كارد على السحب: ' + '، '.join(said), '') if said else None


def _due(entry, obj, changes):
    """Staff decide one thing about a fee a seller owes: to forgive it."""
    if obj is None or 'waived' not in changes or not obj.waived:
        return None
    return f'أسقط {{who}} أجرة توصيل مستحقة عن {_name(obj.user)}: {_iqd(obj.waived)}', obj.waived_note


def _moved(entry, obj, changes):
    if obj is None or entry.action != 0:
        return None
    return (f'نقل {{who}} طلب التوصيل #{obj.order_id} من «{obj.from_company or "—"}» إلى «{obj.to_company}»',
            obj.reason)


SPECIAL = {
    'withdrawalrequest': _withdrawal, 'walletcorrection': _correction, 'transferbatch': _batch,
    'moneysnapshot': _snapshot, 'user': _user, 'storebadge': _badge, 'dispute': _dispute,
    'storecoupon': _coupon, 'cashsettlement': _courier, 'deliverytransfer': _moved, 'tripdue': _due,
    'withdrawalfee': _withdrawal_fee,
}
RELATED = {
    'withdrawalrequest': ('user',), 'walletcorrection': ('user',), 'storebadge': ('store',),
    'transferbatch': (), 'moneysnapshot': (), 'user': (), 'dispute': (), 'storecoupon': ('store',),
    'cashsettlement': ('company',), 'deliverytransfer': ('from_company', 'to_company'), 'tripdue': ('user',), 'withdrawalfee': (),
}


def _instances(entries):
    """{(content_type_id, pk string): instance} in one query per table."""
    wanted = defaultdict(set)
    for entry in entries:
        if entry.content_type.model in SPECIAL:
            wanted[entry.content_type_id].add(entry.object_pk)
    found = {}
    for ct_id, pks in wanted.items():
        ct = ContentType.objects.get_for_id(ct_id)
        model = ct.model_class()
        if model is None:
            continue
        ids = [int(pk) for pk in pks if str(pk).isdigit()]
        for obj in model._default_manager.filter(pk__in=ids).select_related(*RELATED.get(ct.model, ())):
            found[(ct_id, str(obj.pk))] = obj
    return found


def _link(model, pk):
    if model is None:
        return ''
    try:
        return reverse(f'admin:{model._meta.app_label}_{model._meta.model_name}_change', args=[pk])
    except NoReverseMatch:
        return ''


def describe(entries):
    """LogEntry rows → [{'when','who','actor','text','reason','link','table'}]."""
    entries = list(entries)
    objects = _instances(entries)
    rows = []
    for entry in entries:
        ct = entry.content_type
        model = ct.model_class()
        obj = objects.get((entry.content_type_id, str(entry.object_pk)))
        changes = entry.changes_dict or {}
        said = None
        handler = SPECIAL.get(ct.model)
        if handler is not None and entry.action in (0, 1):
            try:
                said = handler(entry, obj, changes)
            except Exception:
                said = None
        if said is None:
            said = _generic(entry, model, entry.object_repr)
        text, reason = said
        who = _name(entry.actor)
        rows.append({
            'when': entry.timestamp, 'who': who, 'actor': entry.actor,
            'text': text.replace('{who}', who), 'reason': (reason or '').strip(),
            'link': _link(model, entry.object_pk) if entry.action != 2 else '',
            'table': model._meta.verbose_name if model else '',
        })
    return rows


def _on(model_label, ids):
    ids = [str(i) for i in ids if i is not None]
    if not ids:
        return Q(pk__in=[])
    app_label, name = model_label.split('.')
    return Q(content_type__app_label=app_label, content_type__model=name, object_pk__in=ids)


def about_person(person):
    """Every row whose subject is this person: the account, its wallet, its
    money requests and corrections, its store and badges, its disputes."""
    from core.models import (
        Dispute, StoreBadge, TripDue, UserStore, Wallet, WalletCorrection, WithdrawalRequest,
    )

    store_ids = list(UserStore.objects.filter(user=person).values_list('pk', flat=True))
    return (_on('core.user', [person.pk])
            | _on('core.wallet', Wallet.objects.filter(user=person).values_list('pk', flat=True))
            | _on('core.withdrawalrequest', WithdrawalRequest.objects.filter(user=person).values_list('pk', flat=True))
            | _on('core.walletcorrection', WalletCorrection.objects.filter(user=person).values_list('pk', flat=True))
            | _on('core.tripdue', TripDue.objects.filter(user=person).values_list('pk', flat=True))
            | _on('core.userstore', store_ids)
            | _on('core.storebadge', StoreBadge.objects.filter(store_id__in=store_ids).values_list('pk', flat=True))
            | _on('core.dispute', Dispute.objects.filter(Q(complainant=person) | Q(defendant=person))
                  .values_list('pk', flat=True)))


def staff_entries():
    """What people in the panel did; the system's own writes are not decisions."""
    from auditlog.models import LogEntry

    return LogEntry.objects.filter(actor__is_staff=True).select_related('actor', 'content_type')


def in_category(key):
    _title, models = CATEGORIES[key]
    return Q(content_type__app_label='core', content_type__model__in=models)
