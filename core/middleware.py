from django.conf import settings
from django.utils import translation


class AdminLocaleMiddleware:
    """
    Arabic for the admin panel (and its login/2FA pages) and for the API.

    The admin needs it so django-unfold renders dir="rtl" and Django's own
    chrome ("Add", "Delete", "Log out", ...) comes out in Arabic.

    The API needs it because the app shows the server's error text as it is:
    DRF's own messages ("This field is required.", "A valid integer is
    required.", the throttle and permission messages) and Django's password
    validators used to reach the user in English. The app branches on the
    `code` fields, never on this text, so changing its language is safe.

    Everything else stays on LANGUAGE_CODE.
    """

    ADMIN_ADJACENT_PREFIXES = ('/account/',)
    API_PREFIX = '/api/'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        admin_prefix = f'/{settings.ADMIN_URL_PATH}'
        arabic = request.path.startswith(
            (admin_prefix, self.API_PREFIX) + self.ADMIN_ADJACENT_PREFIXES
        )

        translation.activate('ar' if arabic else settings.LANGUAGE_CODE)
        try:
            response = self.get_response(request)
        finally:
            translation.deactivate()

        return response
