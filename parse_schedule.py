"""Fetch the public subway schedule zip, parse it, and post kind=schedule.

URLs and the token come from the environment. They are not printed.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict


def _env(name):
    value = (os.environ.get(name) or '').strip()
    if not value:
        print(f'Missing {name}', file=sys.stderr)
        raise SystemExit(1)
    return value


def _slug(route_id, short_name):
    if route_id == 'SI':
        return 'sir'
    return f'{(short_name or route_id).lower()}-train'


def _station_slug(name, stop_id, used):
    text = re.sub(r'\bsq\b', 'square', (name or '').lower())
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-') or stop_id.lower()
    if text in used:
        text = f'{text}-{stop_id.lower()}'
    used.add(text)
    return text


def _thin(points):
    if len(points) < 3:
        return [[round(lat, 5), round(lon, 5)] for lat, lon in points]
    kept = [points[0]]
    for lat, lon in points[1:]:
        prev_lat, prev_lon = kept[-1]
        if abs(lat - prev_lat) + abs(lon - prev_lon) >= 0.0004:
            kept.append((lat, lon))
    if kept[-1] != points[-1]:
        kept.append(points[-1])
    return [[round(lat, 5), round(lon, 5)] for lat, lon in kept]


def _download(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'USALiveTrainsBridge/1.0'})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def _read_zip(blob):
    archive = zipfile.ZipFile(io.BytesIO(blob))

    def rows(name):
        with archive.open(name) as handle:
            text = io.TextIOWrapper(handle, encoding='utf-8-sig', newline='')
            yield from csv.DictReader(text)

    parents = {}
    children = {}
    for row in rows('stops.txt'):
        if row.get('location_type') == '1':
            parents[row['stop_id']] = {
                'name': row['stop_name'],
                'lat': float(row['stop_lat']),
                'lon': float(row['stop_lon']),
            }
        elif row.get('parent_station'):
            children[row['stop_id']] = row['parent_station']

    def parent_of(stop_id):
        if stop_id in parents:
            return stop_id
        return children.get(stop_id, '')

    routes = []
    for row in rows('routes.txt'):
        routes.append(row)

    trips = {}
    for row in rows('trips.txt'):
        trips[row['trip_id']] = row

    sequences = defaultdict(list)
    for row in rows('stop_times.txt'):
        trip = trips.get(row['trip_id'])
        if trip is None:
            continue
        parent = parent_of(row['stop_id'])
        bucket = sequences[row['trip_id']]
        if parent and (not bucket or bucket[-1] != parent):
            bucket.append(parent)

    chosen = {}
    headsigns = defaultdict(set)
    for trip_id, trip in trips.items():
        seq = sequences.get(trip_id) or []
        if len(seq) < 2:
            continue
        key = (trip['route_id'], trip.get('direction_id') or '0')
        sign = (trip.get('trip_headsign') or '').strip()
        if sign:
            headsigns[key].add(sign)
        current = chosen.get(key)
        if current is None or len(seq) > len(current[0]):
            chosen[key] = (seq, trip.get('shape_id') or '', sign)

    needed = {item[1] for item in chosen.values() if item[1]}
    shapes = defaultdict(list)
    if needed:
        for row in rows('shapes.txt'):
            shape_id = row.get('shape_id')
            if shape_id not in needed:
                continue
            shapes[shape_id].append((
                int(row.get('shape_pt_sequence') or 0),
                float(row['shape_pt_lat']),
                float(row['shape_pt_lon']),
            ))

    served = defaultdict(set)
    for trip_id, seq in sequences.items():
        trip = trips.get(trip_id)
        if trip and seq:
            served[trip['route_id']].update(seq)

    lines = {}
    for route in routes:
        route_id = route['route_id']
        short_name = (route.get('route_short_name') or route_id).strip() or route_id
        slug = _slug(route_id, short_name)
        directions = []
        for direction_id in ('0', '1'):
            picked = chosen.get((route_id, direction_id))
            if not picked:
                continue
            seq, shape_id, sign = picked
            stops = []
            for stop_id in seq:
                station = parents.get(stop_id)
                if not station:
                    continue
                stops.append({
                    'stop_id': stop_id,
                    'name': station['name'],
                    'slug': None,
                    'has_page': False,
                    'latitude': round(station['lat'], 6),
                    'longitude': round(station['lon'], 6),
                })
            if len(stops) < 2:
                continue
            raw = [item[1:] for item in sorted(shapes.get(shape_id) or [])]
            track = _thin(raw) if len(raw) > 1 else [
                [stop['latitude'], stop['longitude']] for stop in stops
            ]
            others = sorted(name for name in headsigns[(route_id, direction_id)] if name and name != sign)
            directions.append({
                'direction_id': direction_id,
                'headsign': sign or stops[-1]['name'],
                'other_headsigns': others[:8],
                'stop_count': len(stops),
                'stops': stops,
                'track': track,
            })
        if not directions:
            continue
        lines[slug] = {
            'route_id': route_id,
            'slug': slug,
            'short_name': short_name,
            'long_name': (route.get('route_long_name') or short_name).strip(),
            'color': (route.get('route_color') or '000000').strip() or '000000',
            'text_color': (route.get('route_text_color') or 'FFFFFF').strip() or 'FFFFFF',
            'directions': directions,
        }
    route_by_id = {line['route_id']: line for line in lines.values()}
    used_slugs = set()
    stations = {}
    for stop_id, station in parents.items():
        serving = []
        for route_id, stop_ids in served.items():
            if stop_id not in stop_ids:
                continue
            line = route_by_id.get(route_id)
            if not line:
                continue
            serving.append({
                'route_id': route_id,
                'short_name': line['short_name'],
                'long_name': line['long_name'],
                'color': line['color'],
                'text_color': line['text_color'],
                'slug': line['slug'],
                'has_page': True,
            })
        if not serving:
            continue
        slug = _station_slug(station['name'], stop_id, used_slugs)
        station['page_slug'] = slug
        stations[slug] = {
            'slug': slug,
            'name': station['name'],
            'stop_ids': [stop_id],
            'latitude': round(station['lat'], 6),
            'longitude': round(station['lon'], 6),
            'lines': serving,
            'connected': [],
        }
    feed = {}
    try:
        for row in rows('feed_info.txt'):
            feed = {
                'publisher': row.get('feed_publisher_name') or '',
                'feed_version': row.get('feed_version') or '',
                'feed_start_date': row.get('feed_start_date') or '',
                'feed_end_date': row.get('feed_end_date') or '',
            }
            break
    except KeyError:
        feed = {}
    for line in lines.values():
        for direction in line.get('directions') or []:
            for stop in direction.get('stops') or []:
                parent = parents.get(stop['stop_id'])
                page_slug = parent.get('page_slug') if isinstance(parent, dict) else None
                if page_slug:
                    stop['slug'] = page_slug
                    stop['has_page'] = True
    return {'kind': 'schedule', 'lines': lines, 'stations': stations, 'feed': feed}


def _post(url, token, payload):
    body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    request = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'User-Agent': 'USALiveTrainsBridge/1.0',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            status = response.status
            answer = response.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:
        print(f'schedule post failed status={error.code}', file=sys.stderr)
        raise SystemExit(1) from None
    except urllib.error.URLError:
        print('schedule post failed', file=sys.stderr)
        raise SystemExit(1) from None
    print(f'schedule post {status} lines={len(payload["lines"])} stations={len(payload["stations"])} bytes={len(body)}')
    if status >= 300:
        print(answer[:300], file=sys.stderr)
        raise SystemExit(1)


def main():
    url = _env('METRO_INGEST_URL')
    token = _env('METRO_INGEST_TOKEN')
    zip_url = _env('GTFS_SUBWAY_URL')
    payload = _read_zip(_download(zip_url))
    if not payload['lines']:
        print('Schedule parse produced no lines', file=sys.stderr)
        raise SystemExit(1)
    _post(url, token, payload)


if __name__ == '__main__':
    main()
