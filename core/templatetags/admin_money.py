"""{{ amount|iqd }} → 250,000 — مبالغ اللوحة بفاصلة الآلاف دائماً.

اللوحة تعمل بالعربية (AdminLocaleMiddleware)، وصيغة Django العربية تجعل فاصل
الآلاف نقطة: intcomma تكتب 100000 «100.000»، وهذه تُقرأ مئة. في صفحة فيها
أرصدة ومبالغ سحب لا يُحتمل هذا اللبس، فالمبالغ تُكتب هنا كما يكتبها التطبيق
وكما تكتبها رسائل الإدارة: أرقام لاتينية وفاصلة.
"""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def iqd(value):
    try:
        return '{:,.0f}'.format(Decimal(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        return value


@register.filter
def iqd_abs(value):
    """For an amount whose word beside it already says which way it goes."""
    try:
        return iqd(abs(Decimal(value or 0)))
    except (InvalidOperation, TypeError, ValueError):
        return value


@register.filter
def days_ar(value):
    """6 → «6 أيام»، 2 → «يومين»، 15 → «15 يوماً»."""
    from core.inbox.queues import _count_ar
    try:
        return _count_ar(int(value), 'يوم', 'يومين', 'أيام', 'يوماً')
    except (TypeError, ValueError):
        return value


@register.filter
def orders_ar(value):
    from core.inbox.queues import _count_ar
    try:
        return _count_ar(int(value), 'طلب واحد', 'طلبان', 'طلبات', 'طلباً')
    except (TypeError, ValueError):
        return value
