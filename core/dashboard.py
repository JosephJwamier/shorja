"""Wired via UNFOLD['DASHBOARD_CALLBACK'] in settings.py — Unfold calls this
on every admin index render and merges what it returns into the template
context (see unfold.sites.UnfoldAdminSite.index).

The index is «ما ينتظرك» (core/inbox, phase 2 of the admin redesign,
2026-12-09): what waits for this staff member's decision, the overdue
first. The charts that were here are on the reports page now
(core/inbox/views.reports_view, templates/admin/reports.html).
"""
from django.urls import reverse

from .inbox import queues
from .monitoring.views import can_view


def dashboard_callback(request, context):
    user = request.user
    rows = queues.rows_for(user)
    context['inbox'] = {
        'rows': rows,
        'overdue': sum(1 for row in rows if row['overdue']),
        'queues': queues.summary_for(user, rows),
        'strip': queues.strip_for(user),
        'health': queues.health_problems(user),
        'decisions': queues.recent_decisions(user),
        'claim_url': reverse('admin-inbox-claim'),
        'reports_url': reverse('admin-reports') if can_view(user) else '',
    }
    return context
