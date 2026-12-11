"""What the app's map shows: circles with counts from afar, single products
close up.

The map used to ask for whole products, a hundred at a time, and draw every one
it was given. Here the database groups what is on sale into squares of the
ground, so the answer grows with the size of the screen and not with the number
of products; and what is sent for each is what its marker draws.

The squares are fixed to the ground, not to the caller's screen. Two people
looking at almost the same streets ask for the same squares, so one answer
serves both (`CACHE_SECONDS`), and a circle does not jump when the map is
nudged.
"""
import hashlib
import logging
import math

from django.core.cache import cache
from django.db.models import Count, FloatField, Max, Min, Sum, Value
from django.db.models.functions import Cast, Floor

from ..models import Category, Item, ItemImage, UserStore
from .open_sellers import open_seller_q

logger = logging.getLogger(__name__)

# A square is this many points of the screen across, and two markers closer
# than MARKER would be drawn one over the other: they are joined.
SQUARE = 80
MARKER = 46
MIN_ZOOM, MAX_ZOOM = 4.0, 18.0
# Whatever zoom is claimed for it, an area is never cut finer than this.
MOST_SQUARES_ACROSS = 24
CACHE_SECONDS = 60
CACHE_PREFIX = 'map:v1:'


class BadArea(ValueError):
    """The area asked for is not one."""


def parse_bbox(text):
    """'west,south,east,north' -> four floats."""
    try:
        west, south, east, north = (float(part) for part in str(text).split(','))
    except (TypeError, ValueError):
        raise BadArea('bbox')
    # NaN fails every comparison, so it lands here too.
    if not (-180 <= west <= east <= 180 and -85 <= south <= north <= 85):
        raise BadArea('bbox')
    return west, south, east, north


def parse_zoom(text):
    try:
        zoom = float(text)
    except (TypeError, ValueError):
        raise BadArea('zoom')
    if not math.isfinite(zoom):
        raise BadArea('zoom')
    # Half steps: between two of them everyone shares the same squares.
    return math.floor(min(max(zoom, MIN_ZOOM), MAX_ZOOM) * 2) / 2


# ---------------------------------------------------------------- categories

def category_roots():
    """{category id: the id of the section at the top of its branch}."""
    parents = dict(Category.objects.values_list('id', 'parent_id'))
    roots = {}
    for start in parents:
        at, seen = start, set()
        # A loop made by hand in the admin must not hang the map.
        while parents.get(at) is not None and at not in seen:
            seen.add(at)
            at = parents[at]
        roots[start] = at
    return roots


def _sections(counts):
    """[{id, name, count}] of the sections in `counts`, fullest first."""
    names = {c.id: c.name_ar or c.name for c in Category.objects.filter(id__in=counts)}
    return [{'id': pk, 'name': names.get(pk, ''), 'count': n}
            for pk, n in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]


# ---------------------------------------------------------------- what is on it

def items_on_map(governorate=''):
    queryset = Item.objects.filter(
        open_seller_q('owner'), status='active',
        current_location__latitude__isnull=False, current_location__longitude__isnull=False)
    return queryset.filter(current_location__state=governorate) if governorate else queryset


def stores_on_map(governorate=''):
    queryset = UserStore.objects.filter(
        is_active=True, user__is_active=True,
        default_location__latitude__isnull=False, default_location__longitude__isnull=False)
    return queryset.filter(default_location__state=governorate) if governorate else queryset


def within(queryset, place, bbox):
    west, south, east, north = bbox
    return queryset.filter(**{
        f'{place}__latitude__gte': south, f'{place}__latitude__lte': north,
        f'{place}__longitude__gte': west, f'{place}__longitude__lte': east})


class Grid:
    """The squares covering an area at a zoom."""

    def __init__(self, bbox, zoom):
        west, south, east, north = bbox
        degrees_per_point = 360 / (256 * 2 ** zoom)
        self.dx = max(SQUARE * degrees_per_point, (east - west) / MOST_SQUARES_ACROSS)
        # A degree north is drawn longer than a degree east by 1/cos(latitude).
        # The whole country shares one value, or the squares of two screens
        # would not line up.
        squash = math.cos(math.radians(33))
        self.dy = max(self.dx * squash, (north - south) / (2 * MOST_SQUARES_ACROSS))
        self.columns = math.floor(west / self.dx), math.floor(east / self.dx)
        self.rows = math.floor(south / self.dy), math.floor(north / self.dy)
        points = self.dx / SQUARE
        self.near_x, self.near_y = MARKER * points, MARKER * points * squash

    @property
    def key(self):
        return f'{self.dx:.9f}:{self.dy:.9f}:{self.columns}:{self.rows}'

    @property
    def bbox(self):
        """The ground asked of the database: the squares, and one more all
        round, so a marker at the edge joins its neighbours the same way
        whichever screen it is seen on."""
        return ((self.columns[0] - 1) * self.dx, (self.rows[0] - 1) * self.dy,
                (self.columns[1] + 2) * self.dx, (self.rows[1] + 2) * self.dy)

    def covers(self, column, row):
        return (self.columns[0] <= column <= self.columns[1]
                and self.rows[0] <= row <= self.rows[1])

    def count(self, queryset, place, *by):
        """One row per square (and per `by`): how many, where, and how spread."""
        lat = Cast(f'{place}__latitude', FloatField())
        lng = Cast(f'{place}__longitude', FloatField())
        return within(queryset, place, self.bbox).order_by().annotate(
            column=Floor(lng / Value(self.dx)), row=Floor(lat / Value(self.dy)),
        ).values('column', 'row', *by).annotate(
            n=Count('pk'), one=Min('pk'), lat=Sum(lat), lng=Sum(lng),
            south=Min(lat), north=Max(lat), west=Min(lng), east=Max(lng))


class _Mark:
    """One marker: a product, or a circle of several."""
    __slots__ = ('n', 'one', 'lat', 'lng', 'box', 'roots', 'square')

    def __init__(self, square):
        self.n, self.one, self.lat, self.lng = 0, None, 0.0, 0.0
        self.box, self.roots, self.square = None, set(), square

    def take(self, n, one, lat, lng, box, root=None):
        """`lat` and `lng` are sums over the `n`."""
        self.n += n
        self.one = one if self.one is None else min(one, self.one)
        self.lat += lat
        self.lng += lng
        if root is not None:
            self.roots.add(root)
        if self.box is None:
            self.box = list(box)
        else:
            self.box = [min(self.box[0], box[0]), min(self.box[1], box[1]),
                        max(self.box[2], box[2]), max(self.box[3], box[3])]

    @property
    def at(self):
        return self.lat / self.n, self.lng / self.n


def _join_near(marks, grid):
    """Markers that would overlap become one, the fullest keeping its place."""
    kept = []
    for mark in sorted(marks, key=lambda m: (-m.n, m.square)):
        lat, lng = mark.at
        for other in kept:
            at = other.at
            if abs(at[0] - lat) < grid.near_y and abs(at[1] - lng) < grid.near_x:
                other.take(mark.n, mark.one, mark.lat, mark.lng, mark.box)
                other.roots |= mark.roots
                break
        else:
            kept.append(mark)
    return kept


def _marks(rows, grid, root_of=None):
    squares = {}
    for row in rows:
        square = int(row['column']), int(row['row'])
        mark = squares.setdefault(square, _Mark(square))
        mark.take(row['n'], row['one'], row['lat'], row['lng'],
                  (row['west'], row['south'], row['east'], row['north']),
                  root_of(row) if root_of else None)
    return _join_near(squares.values(), grid)


def _circle(mark):
    lat, lng = mark.at
    return {'lat': round(lat, 6), 'lng': round(lng, 6), 'count': mark.n,
            'bbox': [round(edge, 6) for edge in mark.box],
            # Coloured like its section only when all of it is of one.
            'category': next(iter(mark.roots)) if len(mark.roots) == 1 else None}


# ---------------------------------------------------------------- pins

def item_pins(ids, roots=None):
    """{id: what a marker and its card draw}, in three queries whatever the number."""
    roots = category_roots() if roots is None else roots
    pictures = {}
    for item_id, name in ItemImage.objects.filter(item_id__in=ids).order_by(
            'item_id', 'order', 'id').values_list('item_id', 'image'):
        pictures.setdefault(item_id, name)
    storage = ItemImage._meta.get_field('image').storage
    pins = {}
    for row in Item.objects.filter(id__in=ids).order_by().values(
            'id', 'title', 'condition', 'category_id', 'fixed_listing__price',
            'auction_listing__current_price', 'current_location__latitude',
            'current_location__longitude'):
        price = row['fixed_listing__price']
        if price is None:
            price = row['auction_listing__current_price']
        picture = pictures.get(row['id'])
        pins[row['id']] = {
            'id': row['id'], 'title': row['title'], 'condition': row['condition'],
            'category': roots.get(row['category_id'], row['category_id']),
            'price': None if price is None else str(price),
            'image': storage.url(picture) if picture else None,
            'lat': float(row['current_location__latitude']),
            'lng': float(row['current_location__longitude']),
        }
    return pins


def _store_pins(ids):
    storage = UserStore._meta.get_field('logo').storage
    return {row['id']: {
        'id': row['id'], 'name': row['name'],
        'logo': storage.url(row['logo']) if row['logo'] else None,
        'lat': float(row['default_location__latitude']),
        'lng': float(row['default_location__longitude']),
    } for row in UserStore.objects.filter(id__in=ids).order_by().values(
        'id', 'name', 'logo', 'default_location__latitude', 'default_location__longitude')}


def _split(marks, pins_of):
    """(circles, pins). A product gone between the two questions leaves no hole."""
    pins = pins_of([m.one for m in marks if m.n == 1])
    return ([_circle(m) for m in marks if m.n > 1],
            [pins[m.one] for m in marks if m.n == 1 and m.one in pins])


# ---------------------------------------------------------------- the answer

def _remember(key, make):
    """A minute of memory; without the cache, the same answer slower."""
    key = CACHE_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:40]
    try:
        kept = cache.get(key)
    except Exception:
        logger.warning('map cache read failed', exc_info=True)
        return make()
    if kept is None:
        kept = make()
        try:
            cache.set(key, kept, CACHE_SECONDS)
        except Exception:
            logger.warning('map cache write failed', exc_info=True)
    return kept


def _items_layer(grid, governorate, category):
    roots = category_roots()
    rows = list(grid.count(items_on_map(governorate), 'current_location', 'category_id'))

    def root_of(row):
        return roots.get(row['category_id'], row['category_id'])

    here = {}
    for row in rows:
        if grid.covers(int(row['column']), int(row['row'])):
            here[root_of(row)] = here.get(root_of(row), 0) + row['n']
    if category is not None:
        rows = [row for row in rows if root_of(row) == category]
    circles, pins = _split(
        _marks(rows, grid, root_of), lambda ids: item_pins(ids, roots))
    return {'clusters': circles, 'pins': pins, 'categories': _sections(here)}


def _stores_layer(grid, governorate):
    rows = list(grid.count(stores_on_map(governorate), 'default_location'))
    circles, pins = _split(_marks(rows, grid), _store_pins)
    return {'clusters': circles, 'pins': pins, 'total': sum(
        row['n'] for row in rows if grid.covers(int(row['column']), int(row['row'])))}


def _governorate_sections(governorate):
    roots, counts = category_roots(), {}
    for category_id, n in items_on_map(governorate).order_by().values_list(
            'category_id').annotate(n=Count('pk')):
        root = roots.get(category_id, category_id)
        counts[root] = counts.get(root, 0) + n
    return _sections(counts)


def map_area(bbox, zoom, governorate='', category=None, items=True, stores=True):
    """Everything the map draws for an area.

    The counts are of the area on screen; with a governorate chosen they are of
    the whole governorate, however far in the map is.
    """
    grid = Grid(bbox, zoom)
    answer = {'items': None, 'stores': None}
    if items:
        layer = dict(_remember(
            f'items:{grid.key}:{governorate}:{category}',
            lambda: _items_layer(grid, governorate, category)))
        if governorate:
            layer['categories'] = _remember(
                f'sections:{governorate}', lambda: _governorate_sections(governorate))
        layer['total'] = sum(section['count'] for section in layer['categories']
                             if category is None or section['id'] == category)
        answer['items'] = layer
    if stores:
        layer = dict(_remember(
            f'stores:{grid.key}:{governorate}', lambda: _stores_layer(grid, governorate)))
        if governorate:
            layer['total'] = _remember(
                f'storecount:{governorate}', lambda: stores_on_map(governorate).count())
        answer['stores'] = layer
    return answer


def stores_in(bbox, governorate=''):
    """The shops under one circle: one building of a market, A to Z."""
    return within(stores_on_map(governorate), 'default_location', bbox).order_by('name', 'id')


def store_pins(ids):
    return _store_pins(ids)


def items_in(bbox, governorate='', category=None):
    """The products under one circle, newest first."""
    queryset = within(items_on_map(governorate), 'current_location', bbox)
    if category is not None:
        queryset = queryset.filter(category_id__in=[
            pk for pk, root in category_roots().items() if root == category])
    return queryset.order_by('-created_at', '-id')
