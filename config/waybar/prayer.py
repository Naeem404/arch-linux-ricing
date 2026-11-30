#!/usr/bin/env python3
import fcntl
import json
import math
import os
import re
import subprocess
import time
import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CONFIG = Path.home() / '.config' / 'waybar' / 'prayer.conf'
CACHE = Path.home() / '.cache' / 'waybar-prayer.json'
LOCATION = Path.home() / '.cache' / 'waybar-prayer-location.json'

DEFAULT_METHOD = 3
DEFAULT_SCHOOL = 0
DEFAULT_MAX_AGE_HOURS = 3
RETRY_SECONDS = 600
RETRY_SECONDS_NO_LOCATION = 120
REFETCH_KM = 5
IP_AGREE_KM = 25
MAX_WIFI_ACCURACY_M = 20000
USER_AGENT = 'waybar-prayer/2.0'

PRAYERS = ['Fajr', 'Sunrise', 'Dhuhr', 'Asr', 'Maghrib', 'Isha']

IP_PROVIDERS = [
    ('http://ip-api.com/json/', lambda d: (d['lat'], d['lon'], d.get('city'), d.get('timezone'))),
    ('https://ipinfo.io/json', lambda d: (*d['loc'].split(','), d.get('city'), d.get('timezone'))),
    ('https://ipapi.co/json/', lambda d: (d['latitude'], d['longitude'], d.get('city'), d.get('timezone'))),
]


def read_conf(path):
    cfg = {}
    if not path.is_file():
        return cfg
    with open(path) as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if not line or '=' not in line:
                continue
            k, v = line.split('=', 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def http_json(url, payload=None, timeout=6):
    headers = {'User-Agent': USER_AGENT}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    with urlopen(Request(url, data=body, headers=headers), timeout=timeout) as r:
        return json.loads(r.read().decode())


def load_json(path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def distance_km(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a['lat'], a['lon'], b['lat'], b['lon']))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def system_tz():
    path = os.path.realpath('/etc/localtime')
    return path.split('zoneinfo/', 1)[1] if 'zoneinfo/' in path else ''


def network_fingerprint():
    """Default gateway + its MAC, read from /proc so it is cheap to check every run."""
    try:
        routes = Path('/proc/net/route').read_text().splitlines()[1:]
    except OSError:
        return ''
    for line in routes:
        f = line.split()
        if len(f) > 2 and f[1] == '00000000':
            gw_hex = f[2]
            gw_ip = '.'.join(str(int(gw_hex[i:i + 2], 16)) for i in (6, 4, 2, 0))
            mac = ''
            try:
                for arp in Path('/proc/net/arp').read_text().splitlines()[1:]:
                    a = arp.split()
                    if a and a[0] == gw_ip:
                        mac = a[3]
                        break
            except OSError:
                pass
            return f'{f[0]}/{gw_ip}/{mac}'
    return ''


def wifi_access_points():
    """Access points from NetworkManager's existing scan list (no new scan is triggered)."""
    try:
        out = subprocess.run(
            ['nmcli', '-t', '-f', 'IN-USE,BSSID,SIGNAL,SSID', 'dev', 'wifi', 'list', '--rescan', 'no'],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except Exception:
        return []
    aps = []
    for line in out.splitlines():
        parts = [p.replace('\\:', ':') for p in re.split(r'(?<!\\):', line)]
        if len(parts) < 4:
            continue
        in_use, bssid, signal, ssid = parts[0], parts[1].lower(), parts[2], ':'.join(parts[3:])
        if not re.fullmatch(r'([0-9a-f]{2}:){5}[0-9a-f]{2}', bssid):
            continue
        # A connected AP with a locally administered MAC is usually a phone hotspot that moves with you.
        if (in_use == '*' and int(bssid[1], 16) & 2) or ssid.endswith('_nomap'):
            continue
        ap = {'macAddress': bssid}
        if signal.isdigit():
            ap['signalStrength'] = int(signal) // 2 - 100
        aps.append(ap)
    return aps


def locate_wifi():
    aps = wifi_access_points()
    if len(aps) < 2:
        return None
    try:
        d = http_json(
            'https://api.beacondb.net/v1/geolocate',
            {'considerIp': False, 'wifiAccessPoints': aps},
        )
        accuracy = float(d.get('accuracy', 0))
        if accuracy > MAX_WIFI_ACCURACY_M:
            return None
        return {
            'lat': float(d['location']['lat']),
            'lon': float(d['location']['lng']),
            'accuracy_m': round(accuracy),
            'source': 'Wi-Fi',
        }
    except Exception:
        return None


def locate_ip(tz, previous):
    """Majority vote across IP providers; a lone or disputed answer is not trusted over a known location."""
    def query(provider):
        url, parse = provider
        try:
            lat, lon, city, hit_tz = parse(http_json(url))
        except Exception:
            return None
        if tz and hit_tz and hit_tz != tz:
            return None
        return {'lat': float(lat), 'lon': float(lon), 'city': city or '', 'source': 'IP'}

    with ThreadPoolExecutor(len(IP_PROVIDERS)) as pool:
        hits = [h for h in pool.map(query, IP_PROVIDERS) if h]
    if not hits:
        return None
    best = max(hits, key=lambda h: sum(distance_km(h, o) <= IP_AGREE_KM for o in hits))
    if sum(distance_km(best, o) <= IP_AGREE_KM for o in hits) >= 2:
        return best
    if previous:
        return previous
    hits[0]['source'] = 'IP, unverified'
    return hits[0]


def reverse_city(lat, lon):
    try:
        d = http_json(
            'https://nominatim.openstreetmap.org/reverse?'
            + urlencode({'format': 'jsonv2', 'lat': lat, 'lon': lon, 'zoom': 10})
        )
        a = d.get('address', {})
        return a.get('city') or a.get('town') or a.get('village') or a.get('municipality') or a.get('county') or ''
    except Exception:
        return ''


def resolve_location(cfg):
    if cfg.get('LAT') and cfg.get('LON'):
        return {'lat': float(cfg['LAT']), 'lon': float(cfg['LON']), 'city': cfg.get('CITY', ''), 'source': 'manual'}

    tz = system_tz()
    net = network_fingerprint()
    now = time.time()
    max_age = float(cfg.get('LOCATION_MAX_AGE_HOURS', DEFAULT_MAX_AGE_HOURS)) * 3600

    state = load_json(LOCATION) or {}
    loc = state.get('location')
    if loc and state.get('tz') == tz and state.get('net') == net and now - state.get('checked_at', 0) < max_age:
        return loc
    backoff = RETRY_SECONDS if loc else RETRY_SECONDS_NO_LOCATION
    if now - state.get('attempted_at', 0) < backoff:
        return loc

    lock = open(LOCATION.with_name(LOCATION.name + '.lock'), 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return loc

    state['attempted_at'] = now
    previous = loc if loc and state.get('tz') == tz else None
    with ThreadPoolExecutor(2) as pool:
        wifi = pool.submit(locate_wifi)
        ip = pool.submit(locate_ip, tz, previous)
        new = wifi.result() or ip.result()
    if new:
        if not new.get('city'):
            if loc and loc.get('city') and distance_km(loc, new) < REFETCH_KM:
                new['city'] = loc['city']
            else:
                new['city'] = reverse_city(new['lat'], new['lon'])
        state.update(location=new, tz=tz, net=net, checked_at=now)
    save_json(LOCATION, state)
    return state.get('location')


def load_or_fetch_prayer(loc, method, school, tz):
    today_api = dt.date.today().strftime('%d-%m-%Y')
    cached = load_json(CACHE)
    req = (cached or {}).get('request', {})
    if (
        req.get('date') == today_api
        and req.get('method') == method
        and req.get('school') == school
        and req.get('tz') == tz
        and 'lat' in req
        and distance_km(req, loc) < REFETCH_KM
    ):
        return cached
    params = {'latitude': loc['lat'], 'longitude': loc['lon'], 'method': method, 'school': school}
    if tz:
        params['timezonestring'] = tz
    try:
        data = http_json(f'https://api.aladhan.com/v1/timings/{today_api}?' + urlencode(params), timeout=15)
        data['request'] = {
            'date': today_api, 'lat': loc['lat'], 'lon': loc['lon'],
            'method': method, 'school': school, 'tz': tz,
        }
        save_json(CACHE, data)
        return data
    except Exception:
        return cached


def parse_time(s):
    s = s.strip().split()[0]
    parts = s.split(':')
    h, m = int(parts[0]), int(parts[1])
    sec = int(parts[2]) if len(parts) > 2 else 0
    return dt.time(h, m, sec)


def fmt12(t):
    h = t.hour % 12
    if h == 0:
        h = 12
    return f'{h}:{t.minute:02d} {"AM" if t.hour < 12 else "PM"}'


def describe_location(loc):
    place = loc.get('city') or f"{loc['lat']:.3f}, {loc['lon']:.3f}"
    source = loc.get('source', '')
    if loc.get('accuracy_m'):
        source += f" ±{loc['accuracy_m']} m"
    return f'{place} ({source})'


def main():
    cfg = read_conf(CONFIG)
    method = int(cfg.get('METHOD', DEFAULT_METHOD))
    school = int(cfg.get('SCHOOL', DEFAULT_SCHOOL))

    loc = resolve_location(cfg)
    if not loc:
        print(json.dumps({
            'text': 'Location?',
            'tooltip': 'Could not detect location. Set LAT/LON in ~/.config/waybar/prayer.conf'
        }))
        return

    data = load_or_fetch_prayer(loc, method, school, system_tz())
    if not data:
        print(json.dumps({'text': 'No data', 'tooltip': 'Prayer API unavailable'}))
        return

    timings = data['data']['timings']
    today = dt.date.today()
    now = dt.datetime.now()

    times = [parse_time(timings[n]) for n in PRAYERS]
    dts = [dt.datetime.combine(today, t) for t in times]

    current_idx = 5
    next_idx = 0
    next_dt = dts[0] + dt.timedelta(days=1)

    for i, pt in enumerate(dts):
        if now < pt:
            next_idx = i
            current_idx = i - 1
            next_dt = pt
            break

    if current_idx < 0:
        current_idx = 5

    if next_idx == 0 and now > dts[5]:
        next_dt = dts[0] + dt.timedelta(days=1)

    current_name = PRAYERS[current_idx]
    current_time = fmt12(times[current_idx])
    next_name = PRAYERS[next_idx]
    next_time = fmt12(times[next_idx])

    remaining = next_dt - now
    total_seconds = int(remaining.total_seconds())
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    rem_str = f'{hours}h {minutes}m' if hours else f'{minutes}m'

    schedule = '\n'.join(f'{n}: {fmt12(parse_time(timings[n]))}' for n in PRAYERS)
    tooltip = (
        f'{current_name} {current_time} — {rem_str} until {next_name} {next_time}\n\n'
        f'{schedule}\n\n{describe_location(loc)}'
    )

    remaining_min = total_seconds // 60
    if 0 < remaining_min <= 30:
        bar_text = f"~{remaining_min} min left"
    else:
        bar_text = current_name

    print(json.dumps({'text': bar_text, 'tooltip': tooltip}))


if __name__ == '__main__':
    main()
