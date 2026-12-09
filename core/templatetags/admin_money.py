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
