from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        from .admin_site import configure_admin_site
        configure_admin_site()

        # Import for side effects: connects the model invariants in signals.py.
        from . import signals  # noqa: F401
        # Import for side effects: registers the database deployment checks
        # (MySQL time zone tables) with the system-check framework.
        from . import checks  # noqa: F401

        self._register_auditlog_models()

    def _register_auditlog_models(self):
        """Track who changed what, and when, on the models where that
        matters most: money movement, dispute outcomes, and account access."""
        from auditlog.registry import auditlog
        from .models import Dispute, Transaction, Wallet, WithdrawalRequest, DepositRequest, User

        auditlog.register(Dispute)
        auditlog.register(Transaction)
        auditlog.register(Wallet)
        # The log keeps every value forever; an account number must not.
        auditlog.register(WithdrawalRequest, exclude_fields=['account_number'])
        auditlog.register(DepositRequest)
        auditlog.register(User, exclude_fields=[
            'password', 'verification_code', 'verification_code_sent_at', 'fcm_token',
        ])
        # The admin's decisions that the readable log («من فعل ماذا»,
        # core/money/audit.py) tells in sentences: badges, which decide who is
        # paid at once; the money pages' corrections, transfer lists and bank
        # checks; and the reports staff decide.
        from .models import MoneySnapshot, Report, StoreBadge, TransferBatch, WalletCorrection
        auditlog.register(StoreBadge)
        auditlog.register(WalletCorrection)
        auditlog.register(TransferBatch)
        auditlog.register(MoneySnapshot)
        auditlog.register(Report)
        # Coupons: one the platform pays for spends its money (money/audit.py).
        from .models import StoreCoupon
        auditlog.register(StoreCoupon)
