"""The one shape of a 500 from an API view that caught something unexpected.

Views used to answer `except Exception as e` with `'errors': str(e)`, so the
exception's own text went to whoever triggered it: a MySQL IntegrityError
names tables and columns, a storage error names the bucket and endpoint, a
KeyError names internal fields. The client needs none of that; the operator
needs all of it, with the traceback, in the log — which Sentry collects.
"""
import logging
import sys

from django.db import IntegrityError
from django.http import Http404
from rest_framework import status
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger('core.api')


ALREADY_THERE = 'هذا مسجّل مسبقاً'
_MYSQL_DUPLICATE = 1062


def is_duplicate(exc):
    """The database refusing a second of something there is one of: a double
    tap, not a fault."""
    return isinstance(exc, IntegrityError) and bool(exc.args) and exc.args[0] == _MYSQL_DUPLICATE


def _already_there():
    return Response({'success': False, 'code': 'duplicate', 'message': ALREADY_THERE, 'error': ALREADY_THERE},
                    status=status.HTTP_400_BAD_REQUEST)


def throttled_text(wait):
    """DRF's own Arabic for a throttle reads «تم حد الطلب. متوقع التوفر خلال
    30 ثواني» — say it the way a person would, in minutes past one."""
    if not wait:
        return 'محاولات كثيرة، انتظر قليلاً ثم حاول مرة أخرى'
    wait = int(wait)
    if wait < 60:
        return f'محاولات كثيرة، حاول بعد {wait} ثانية'
    minutes = -(-wait // 60)
    return f'محاولات كثيرة، حاول بعد {minutes} دقيقة'


def handler(exc, context):
    """REST_FRAMEWORK['EXCEPTION_HANDLER']."""
    if is_duplicate(exc):
        return _already_there()
    if isinstance(exc, Http404):
        # get_object_or_404 says «No Item matches the given query.» — English
        # and naming the model. DRF passes that text through as it is; its
        # own NotFound reads «غير موجود.» in the API's Arabic.
        exc = NotFound()
    response = exception_handler(exc, context)
    if response is not None and isinstance(exc, Throttled):
        response.data = {'detail': throttled_text(exc.wait)}
    return response


def server_error(message):
    """Call inside an `except` block: logs the active exception with its
    traceback, and answers with [message] only."""
    if is_duplicate(sys.exc_info()[1]):
        return _already_there()
    logger.exception(message)
    return Response({'success': False, 'message': message},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR)
