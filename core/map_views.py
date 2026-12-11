"""The app's map (core/services/map_search has the how)."""
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .iraq_governorates import IRAQ_GOVERNORATES
from .services import map_search

_GOVERNORATES = {g['name'] for g in IRAQ_GOVERNORATES}
_LAYERS = {'items': (True, False), 'stores': (False, True), 'both': (True, True)}

# A circle of the closest products is drawn from coordinates rounded to six
# places; a hair of room keeps the ones on its edge.
_ROOM = 0.000002


def _refuse(message):
    return Response({'success': False, 'message': message}, status=status.HTTP_400_BAD_REQUEST)


def _narrowed(request):
    """(governorate, category) as asked for, or ValueError."""
    governorate = request.query_params.get('governorate', '').strip()
    if governorate and governorate not in _GOVERNORATES:
        raise ValueError('المحافظة غير معروفة')
    category = request.query_params.get('category', '').strip()
    if category and not (category.isascii() and category.isdigit() and len(category) < 10):
        raise ValueError('التصنيف غير صالح')
    return governorate, int(category) if category else None


def _with_links(request, rows, field):
    """Links to pictures are made per caller: the remembered rows hold paths,
    because the host they are asked through is not always the same."""
    return [{**row, field: request.build_absolute_uri(row[field]) if row[field] else None}
            for row in rows]


@api_view(['GET'])
@permission_classes([AllowAny])
def map_area(request):
    """GET /api/map/?bbox=west,south,east,north&zoom=12[&governorate=][&category=][&show=items|stores|both]"""
    try:
        bbox = map_search.parse_bbox(request.query_params.get('bbox'))
        zoom = map_search.parse_zoom(request.query_params.get('zoom', 12))
    except map_search.BadArea:
        return _refuse('حدود الخريطة غير صالحة')
    try:
        governorate, category = _narrowed(request)
    except ValueError as problem:
        return _refuse(str(problem))
    items, stores = _LAYERS.get(request.query_params.get('show', 'both'), (True, True))

    answer = map_search.map_area(bbox, zoom, governorate, category, items, stores)
    if answer['items']:
        answer['items'] = {**answer['items'],
                           'pins': _with_links(request, answer['items']['pins'], 'image')}
    if answer['stores']:
        answer['stores'] = {**answer['stores'],
                            'pins': _with_links(request, answer['stores']['pins'], 'logo')}
    return Response({'success': True, **answer})


def _circle_list(request, find, pins_of, picture):
    """One page of what is under a circle that cannot be opened further."""
    from .views import _page_of
    try:
        west, south, east, north = map_search.parse_bbox(request.query_params.get('bbox'))
    except map_search.BadArea:
        return _refuse('حدود الخريطة غير صالحة')
    try:
        governorate, category = _narrowed(request)
    except ValueError as problem:
        return _refuse(str(problem))

    found = find((west - _ROOM, south - _ROOM, east + _ROOM, north + _ROOM), governorate, category)
    ids, next_page = _page_of(request, found.values_list('id', flat=True), 30, 60)
    pins = pins_of(ids)
    return Response({
        'success': True, 'count': found.count(), 'next_page': next_page,
        'data': _with_links(request, [pins[pk] for pk in ids if pk in pins], picture),
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def map_items(request):
    """GET /api/map/items/?bbox=...[&governorate=][&category=][&page=] — the list
    behind a circle that cannot be opened further: one shop, forty products."""
    return _circle_list(request, map_search.items_in, map_search.item_pins, 'image')


@api_view(['GET'])
@permission_classes([AllowAny])
def map_stores(request):
    """GET /api/map/stores/?bbox=...[&governorate=][&page=] — the shops of one
    building: a market keeps its shops on the same spot however close you get."""
    return _circle_list(
        request, lambda bbox, governorate, _: map_search.stores_in(bbox, governorate),
        map_search.store_pins, 'logo')
