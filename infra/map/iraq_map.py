"""Cut Iraq out of the Protomaps planet map, and put it on Cloudflare R2.

    python infra/map/iraq_map.py cut iraq-20261211.pmtiles
    python infra/map/iraq_map.py check iraq-20261211.pmtiles
    python infra/map/iraq_map.py upload iraq-20261211.pmtiles

The planet is one file of some 130 GB with an index of its own (PMTiles v3).
`cut` reads the index, works out which bytes are Iraq's, and asks for those
alone: about half a gigabyte, in a few hundred range requests. Nothing but
Python's standard library; `upload` borrows the project's own R2 settings.

README.md here says when to run it and how to switch the app to the new file.
"""
import argparse
import bisect
import concurrent.futures
import datetime
import gzip
import json
import math
import os
import random
import struct
import sys
import threading
import time
import urllib.request

PLANET = 'https://build.protomaps.com/%s.pmtiles'
# west, south, east, north. A margin round the border: the map must not end at
# the last street of Basra.
IRAQ = (38.7, 29.0, 48.7, 37.5)
# From afar the neighbours are on the screen too.
AROUND, AROUND_ZOOM = (20.0, 8.0, 72.0, 52.0), 7

HEADER = 127
# Bytes between two wanted pieces that are cheaper to take than to ask around.
GAP = 96 * 1024
PIECE = 6 * 1024 * 1024
LEAF = 4096


def fetch(url, start, size):
    """`size` bytes from `start`, however many tries a bad line takes."""
    for attempt in range(10):
        try:
            request = urllib.request.Request(url, headers={
                'Range': 'bytes=%d-%d' % (start, start + size - 1),
                'User-Agent': 'map-extract/1.0'})
            with urllib.request.urlopen(request, timeout=90) as answer:
                body = answer.read()
            if answer.status == 206 and len(body) == size:
                return body
            problem = 'status %s, %d of %d bytes' % (answer.status, len(body), size)
        except OSError as error:
            problem = error
        time.sleep(min(60, 2 ** attempt))
    raise SystemExit('gave up at byte %d: %s' % (start, problem))


# ---------------------------------------------------------------- the format

def read_directory(packed):
    """[(tile id, run, length, offset)]; a run of 0 points at a leaf."""
    raw, at = gzip.decompress(packed), 0

    def number():
        nonlocal at
        value = shift = 0
        while True:
            byte = raw[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value
    count = number()
    ids, last = [], 0
    for _ in range(count):
        last += number()
        ids.append(last)
    runs = [number() for _ in range(count)]
    lengths = [number() for _ in range(count)]
    offsets = []
    for i in range(count):
        value = number()
        offsets.append(offsets[-1] + lengths[i - 1] if value == 0 and i else value - 1)
    return ids, runs, lengths, offsets


def write_directory(entries):
    out = bytearray()

    def number(value):
        while value > 127:
            out.append(value & 127 | 128)
            value >>= 7
        out.append(value)
    number(len(entries))
    last = 0
    for tile, _, _, _ in entries:
        number(tile - last)
        last = tile
    for entry in entries:
        number(entry[1])
    for entry in entries:
        number(entry[2])
    for i, (_, _, _, offset) in enumerate(entries):
        follows = i and offset == entries[i - 1][3] + entries[i - 1][2]
        number(0 if follows else offset + 1)
    return gzip.compress(bytes(out), mtime=0)


def tile_id(z, x, y):
    """Where a tile stands on the Hilbert curve through every zoom."""
    before, side, along = (4 ** z - 1) // 3, 1 << z >> 1, 0
    while side > 0:
        right, down = 1 if x & side else 0, 1 if y & side else 0
        along += side * side * ((3 * right) ^ down)
        if down == 0:
            if right:
                x, y = side - 1 - x, side - 1 - y
            x, y = y, x
        x, y = x & (side - 1), y & (side - 1)
        side >>= 1
    return before + along


class Archive:
    def __init__(self, read):
        self._read, self._leaves = read, {}
        head = read(0, HEADER)
        if head[:8] != b'PMTiles\x03':
            raise SystemExit('not a PMTiles v3 file')
        (self.root_at, self.root_size, self.meta_at, self.meta_size, self.leaf_at, self.leaf_size,
         self.data_at, self.data_size) = struct.unpack('<8Q', head[8:72])
        self.head, self.max_zoom = head, head[101]
        self.root = read_directory(read(self.root_at, self.root_size))

    def metadata(self):
        return json.loads(gzip.decompress(self._read(self.meta_at, self.meta_size)))

    def find(self, tile):
        """(offset, length) within the data, or None."""
        ids, runs, lengths, offsets = self.root
        while True:
            i = bisect.bisect_right(ids, tile) - 1
            if i < 0:
                return None
            if runs[i]:
                return (offsets[i], lengths[i]) if tile < ids[i] + runs[i] else None
            leaf = offsets[i]
            if leaf not in self._leaves:
                self._leaves[leaf] = read_directory(self._read(self.leaf_at + leaf, lengths[i]))
            ids, runs, lengths, offsets = self._leaves[leaf]

    def tile(self, z, x, y):
        found = self.find(tile_id(z, x, y))
        return None if found is None else self._read(self.data_at + found[0], found[1])


def tiles_of(zoom):
    west, south, east, north = AROUND if zoom <= AROUND_ZOOM else IRAQ
    side = 1 << zoom

    def column(lng):
        return min(side - 1, int((lng + 180) / 360 * side))

    def row(lat):
        return min(side - 1, int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * side))
    for x in range(column(west), column(east) + 1):
        for y in range(row(north), row(south) + 1):
            yield x, y


# ---------------------------------------------------------------- cut

def newest_planet():
    for back in range(10):
        day = (datetime.date.today() - datetime.timedelta(days=back)).strftime('%Y%m%d')
        try:
            request = urllib.request.Request(PLANET % day, method='HEAD',
                                             headers={'User-Agent': 'map-extract/1.0'})
            with urllib.request.urlopen(request, timeout=30):
                return PLANET % day
        except OSError:
            continue
    raise SystemExit('no planet build of the last ten days')


def cut(out, url=None):
    url = url or newest_planet()
    planet = Archive(lambda start, size: fetch(url, start, size))
    print('from', url, flush=True)

    wanted = []
    for zoom in range(planet.max_zoom + 1):
        for x, y in tiles_of(zoom):
            tile = tile_id(zoom, x, y)
            found = planet.find(tile)
            if found:
                wanted.append((tile, *found))
    wanted.sort()

    # Our own file: the same pictures (an empty desert is one, used thousands
    # of times), in the order of the tiles.
    place, size, entries = {}, 0, []
    for tile, offset, length in wanted:
        if offset not in place:
            place[offset] = (size, length)
            size += length
        at = place[offset][0]
        if entries and entries[-1][3] == at and entries[-1][0] + entries[-1][1] == tile:
            entries[-1][1] += 1
        else:
            entries.append([tile, 1, length, at])
    print('%d tiles, %d pictures, %.0f MB' % (len(wanted), len(place), size / 1e6), flush=True)

    leaves, root, leaf_size = [], [], 0
    for start in range(0, len(entries), LEAF):
        leaf = write_directory(entries[start:start + LEAF])
        root.append([entries[start][0], 0, len(leaf), leaf_size])
        leaves.append(leaf)
        leaf_size += len(leaf)
    root = write_directory(root)
    if HEADER + len(root) > 16384:
        raise SystemExit('the root index is too big: raise LEAF')
    metadata = gzip.compress(json.dumps(planet.metadata(), ensure_ascii=False).encode(), mtime=0)
    root_at = HEADER
    meta_at = root_at + len(root)
    leaf_at = meta_at + len(metadata)
    data_at = leaf_at + leaf_size
    west, south, east, north = (round(edge * 1e7) for edge in IRAQ)
    head = b'PMTiles\x03' + struct.pack(
        '<11Q', root_at, len(root), meta_at, len(metadata), leaf_at, leaf_size, data_at, size,
        len(wanted), len(entries), len(place)
    ) + bytes([1]) + planet.head[97:100] + bytes([0, planet.max_zoom]) + struct.pack(
        '<4iB2i', west, south, east, north, 6, (west + east) // 2, (south + north) // 2)
    assert len(head) == HEADER

    pieces = []  # [start, end, [(source, length, ours)]]
    for source, (ours, length) in sorted(place.items()):
        if pieces and source - pieces[-1][1] <= GAP and source + length - pieces[-1][0] <= PIECE:
            pieces[-1][1] = max(pieces[-1][1], source + length)
            pieces[-1][2].append((source, length, ours))
        else:
            pieces.append([source, source + length, [(source, length, ours)]])
    total = sum(end - start for start, end, _ in pieces)
    print('%d requests, %.0f MB' % (len(pieces), total / 1e6), flush=True)

    part, lock, taken, shown = out + '.part', threading.Lock(), 0, 0
    with open(part, 'wb') as file:
        file.write(head + root + metadata + b''.join(leaves))
        file.truncate(data_at + size)

        def take(piece):
            start, end, inside = piece
            body = fetch(url, planet.data_at + start, end - start)
            with lock:
                for source, length, ours in inside:
                    file.seek(data_at + ours)
                    file.write(body[source - start:source - start + length])
            return end - start
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for size_taken in pool.map(take, pieces):
                taken += size_taken
                if taken - shown > 20e6:
                    shown = taken
                    print('%3d%%' % (100 * taken / total), flush=True)
    os.replace(part, out)
    print('done', out, '%.0f MB' % (os.path.getsize(out) / 1e6), flush=True)
    return url


# ---------------------------------------------------------------- check, upload

def check(path, url=None):
    """Two hundred tiles at random, byte for byte against the planet, and every
    one of them opens."""
    with open(path, 'rb') as file:
        def read(start, size):
            file.seek(start)
            return file.read(size)
        ours = Archive(read)
        url = url or newest_planet()
        planet = Archive(lambda start, size: fetch(url, start, size))
        chosen = random.sample(list(tiles_of(15)), 120) + random.sample(list(tiles_of(12)), 60)
        chosen = [(15, *t) for t in chosen[:120]] + [(12, *t) for t in chosen[120:]] + [
            (z, *t) for z in (0, 3, 6, 8, 10) for t in list(tiles_of(z))[:4]]
        # And where people are.
        chosen += [(15, 20422, 13144), (14, 10211, 6572), (13, 5105, 3286)]
        there = 0
        for z, x, y in chosen:
            mine = ours.tile(z, x, y)
            if mine != planet.tile(z, x, y):
                raise SystemExit('tile %d/%d/%d is not the planet\'s' % (z, x, y))
            if mine:
                gzip.decompress(mine)
                there += 1
    print('%d tiles match, %d of them with something on them' % (len(chosen), there))


def upload(path):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'balla.settings')
    import django
    django.setup()
    from django.conf import settings
    from core.aws_utils import get_s3_client
    key = 'maps/' + os.path.basename(path)
    total, sent, shown = os.path.getsize(path), 0, 0
    lock = threading.Lock()

    def progress(size):
        nonlocal sent, shown
        with lock:
            sent += size
            if sent - shown > 20e6 or sent == total:
                shown = sent
                print('%3d%%' % (100 * sent / total), flush=True)
    get_s3_client().upload_file(path, settings.AWS_STORAGE_BUCKET_NAME, key, Callback=progress, ExtraArgs={
        'ContentType': 'application/vnd.pmtiles',
        # The name carries the date, so what is under it never changes.
        'CacheControl': 'public, max-age=31536000, immutable'})
    print('MAP_PMTILES_URL=%s/%s' % (settings.REELS_PUBLIC_BASE_URL.rstrip('/'), key))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('what', choices=['cut', 'check', 'upload'])
    parser.add_argument('file')
    parser.add_argument('--planet', help='a build other than the newest')
    asked = parser.parse_args()
    if asked.what == 'upload':
        upload(asked.file)
    else:
        (cut if asked.what == 'cut' else check)(asked.file, asked.planet)
