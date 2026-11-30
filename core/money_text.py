"""How an amount reads in a message: «25,000 د.ع», never «25000.00 د.ع».

Every bid, outbid and win message used to print the stored Decimal as is,
so a person read two meaningless zeros after every price."""
from decimal import Decimal, InvalidOperation


def iqd(amount):
    """`25000.00` → `25,000 د.ع`. None and junk read as 0."""
    try:
        value = Decimal(str(amount if amount is not None else 0))
    except (InvalidOperation, ValueError):
        value = Decimal(0)
    return '{:,.0f} د.ع'.format(value)
