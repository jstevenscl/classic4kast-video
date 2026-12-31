"""
Environment Canada adapter (api.weather.gc.ca, citypageweather-realtime
collection). Reuses the same endpoint EDM's Ticker feature already uses for
Canadian weather alerts (backend/app/services/ticker_weather_service.py) --
confirmed live it also returns current conditions, hourly forecast, and
daily forecast in ONE response (cheaper than NWS's 3-endpoint chain).

Also reuses Ticker's existing 844-city ca_city_names.json for city ID
lookup (backend/app/data/ca_city_names.json) rather than a new geocoding
step -- see build_city_id_lookup().

Icon selection: matches on EC's own English condition text rather than its
numeric iconCode -- no independently-verifiable public legend for that
scheme was found. Day/night determined via a real sun-elevation
calculation (astral), not a guessed code parity. Known v1 gap: EC's
condition-text vocabulary is large and this list isn't exhaustive; unmatched
conditions fall back to 'No-Data' rather than guessing.
"""
import json
import os
from datetime import datetime, timezone

import httpx
from astral import LocationInfo
from astral.sun import sun

EC_BASE = 'https://api.weather.gc.ca/collections/citypageweather-realtime/items'
HEADERS = {'Accept': 'application/json'}

_CA_CITY_NAMES_PATH = os.path.join(os.path.dirname(__file__), '..', '..', '..', 'backend', 'app', 'data', 'ca_city_names.json')

_CONDITION_ICON = {
	'sunny': 'Sunny', 'clear': 'Sunny', 'mainly sunny': 'Sunny', 'mainly clear': 'Sunny',
	'a few clouds': 'Mostly-Clear', 'partly cloudy': 'Partly-Cloudy', 'mostly cloudy': 'Cloudy', 'cloudy': 'Cloudy',
	'overcast': 'Cloudy', 'increasing cloudiness': 'Cloudy', 'decreasing cloudiness': 'Partly-Cloudy',
	'fog': 'Fog', 'fog patches': 'Fog', 'haze': 'Fog', 'smoke': 'Smoke',
	'rain': 'Rain', 'light rain': 'Rain', 'heavy rain': 'Rain', 'rain showers': 'Shower', 'showers': 'Shower',
	'chance of showers': 'Shower', 'drizzle': 'Rain', 'freezing rain': 'Freezing-Rain', 'freezing drizzle': 'Freezing-Rain',
	'snow': 'Light-Snow', 'light snow': 'Light-Snow', 'heavy snow': 'Heavy-Snow', 'snow showers': 'Light-Snow',
	'flurries': 'Light-Snow', 'blowing snow': 'Blowing-Snow', 'blizzard': 'Blowing-Snow',
	'ice pellets': 'Sleet', 'rain and snow': 'Rain-Snow', 'rain or snow': 'Rain-Snow',
	'thunderstorms': 'Thunderstorm', 'thunderstorm': 'Thunderstorm', 'severe thunderstorm': 'Thunderstorm',
	'risk of thunderstorms': 'Scattered-Thunderstorms-Day', 'windy': 'Windy', 'wind': 'Windy',
}
_NIGHT_ICON = {'Sunny': 'Clear', 'Mostly-Clear': 'Mostly-Clear', 'Partly-Cloudy': 'Partly-Cloudy'}

# EC's own icon numbering (weather.gc.ca/weathericons/NN.gif); 30-39 are the
# night variants, so the code already says day or night for the period it
# describes. -- found live 2026-12-31: matching text alone drew No-Data for
# everyday phrasing ('A mix of sun and cloud', 'Chance of flurries'), and
# judged day/night by the current time even for later periods.
_CODE_ICON = {
	0: 'Sunny', 1: 'Sunny', 2: 'Partly-Cloudy', 3: 'Cloudy', 4: 'Cloudy', 5: 'Partly-Cloudy',
	6: 'Shower', 7: 'Rain-Snow', 8: 'Light-Snow', 9: 'Scattered-Thunderstorms-Day', 10: 'Cloudy',
	11: 'Rain', 12: 'Shower', 13: 'Rain', 14: 'Freezing-Rain', 15: 'Rain-Snow', 16: 'Light-Snow',
	17: 'Light-Snow', 18: 'Heavy-Snow', 19: 'Thunderstorm', 23: 'Fog', 24: 'Fog', 25: 'Blowing-Snow',
	26: 'Light-Snow', 27: 'Sleet', 28: 'Rain',
	30: 'Clear', 31: 'Mostly-Clear', 32: 'Partly-Cloudy', 33: 'Cloudy', 34: 'Cloudy', 35: 'Partly-Cloudy',
	36: 'Shower', 37: 'Rain-Snow', 38: 'Light-Snow', 39: 'Scattered-Thunderstorms-Night',
	40: 'Blowing-Snow', 41: 'Windy', 42: 'Windy', 43: 'Windy', 44: 'Smoke', 45: 'Windy',
	46: 'Thunderstorm', 47: 'Thunderstorm', 48: 'Windy',
}

_city_name_cache = None


def build_city_id_lookup():
	"""Loads Ticker's existing ca_city_names.json once. Returns {city_id: {'en':.., 'fr':..}}."""
	global _city_name_cache
	if _city_name_cache is None:
		try:
			with open(_CA_CITY_NAMES_PATH, encoding='utf-8') as f:
				_city_name_cache = json.load(f)
		except FileNotFoundError:
			_city_name_cache = {}
	return _city_name_cache


def kpa_to_inhg(kpa):
	return round(kpa * 0.2953, 2) if kpa is not None else None


def km_to_mi(km):
	return round(km * 0.621371) if km is not None else None


def is_night(lat, lon):
	loc = LocationInfo(latitude=lat, longitude=lon)
	now = datetime.now(timezone.utc)
	s = sun(loc.observer, date=now.date(), tzinfo=timezone.utc)
	return not (s['sunrise'] <= now <= s['sunset'])


def icon_from_condition(condition_text, lat, lon):
	base = _CONDITION_ICON.get(condition_text.strip().lower(), 'No-Data')
	if base != 'No-Data' and is_night(lat, lon):
		return _NIGHT_ICON.get(base, base)
	return base


def _icon(node, condition_text, lat, lon):
	"""node: EC's {'value': N, ...} icon object; falls back to the condition text."""
	try:
		return _CODE_ICON[int(node['value'])]
	except (KeyError, TypeError, ValueError):
		return icon_from_condition(condition_text, lat, lon)


async def _fetch(city_id):
	async with httpx.AsyncClient(follow_redirects=True) as client:
		r = await client.get(f'{EC_BASE}/{city_id}', headers=HEADERS, timeout=15)
		r.raise_for_status()
		return r.json()['properties']


def _fmt_temp(temp_c, units):
	if temp_c is None:
		return '--'
	return f"{round(temp_c * 9 / 5 + 32)}°" if units == 'imperial' else f"{round(temp_c)}°"


def _fmt_wind(dir_text, speed_kmh, units):
	speed = (km_to_mi(speed_kmh) if units == 'imperial' else round(speed_kmh)) if speed_kmh is not None else 0
	return f"{dir_text or 'VAR'}  {speed}"


async def fetch_current_conditions(city_id, lat, lon, units='imperial'):
	props = await _fetch(city_id)
	cc = props['currentConditions']

	temp_c = cc.get('temperature', {}).get('value', {}).get('en')
	condition = cc.get('condition', {}).get('en', '') or ''
	humidity = cc.get('relativeHumidity', {}).get('value', {}).get('en')
	dewpoint_c = cc.get('dewpoint', {}).get('value', {}).get('en')
	pressure_kpa = cc.get('pressure', {}).get('value', {}).get('en')
	wind_speed_kmh = cc.get('wind', {}).get('speed', {}).get('value', {}).get('en')
	wind_dir = cc.get('wind', {}).get('direction', {}).get('value', {}).get('en')
	pressure = f"{kpa_to_inhg(pressure_kpa)}" if units == 'imperial' \
		else (f"{round(pressure_kpa * 10)} hPa" if pressure_kpa is not None else '--')

	return {
		'location': props['name']['en'][:20],  # matches real WS4KP's 20-char location limit
		'temp': _fmt_temp(temp_c, units),
		'condition': condition or 'Unknown',
		'icon': _icon(cc.get('iconCode'), condition, lat, lon),
		'humidity': f"{humidity}%" if humidity is not None else '--',
		'dewpoint': _fmt_temp(dewpoint_c, units),
		'ceiling': 'Unlimited',  # not present in this endpoint
		'visibility': '10 mi.' if units == 'imperial' else '16 km',  # not present in this endpoint -- placeholder, needs a separate source if this matters
		'pressure': pressure if pressure_kpa is not None else '--',
		'wind': _fmt_wind(wind_dir, wind_speed_kmh, units),
		'heatindex': _fmt_temp(temp_c, units),
	}


async def fetch_hourly_forecast(city_id, lat, lon, hours=5, units='imperial', tz=None):
	props = await _fetch(city_id)
	entries = props.get('hourlyForecastGroup', {}).get('hourlyForecasts', [])[:hours]

	out = []
	for e in entries:
		temp_c = e.get('temperature', {}).get('value', {}).get('en')
		condition = e.get('condition', {}).get('en', '') or ''
		wind_kmh = e.get('wind', {}).get('speed', {}).get('value', {}).get('en')
		wind_dir = e.get('wind', {}).get('direction', {}).get('value', {}).get('en')
		ts = e.get('timestamp')
		hour_label = _format_hour(ts, tz) if ts else '--'
		temp_str = _fmt_temp(temp_c, units).rstrip('°')
		out.append({
			'hour': hour_label,
			'temp': temp_str,
			'like': temp_str,
			'wind': _fmt_wind(wind_dir, wind_kmh, units),
			'icon': _icon(e.get('iconCode'), condition, lat, lon),
		})
	return out


def _format_hour(iso_time, tz=None):
	# EC timestamps are UTC -- show them in the channel's own zone.
	dt = datetime.fromisoformat(iso_time.replace('Z', '+00:00')).astimezone(tz or timezone.utc)
	return dt.strftime('%a %-I %p')


async def fetch_extended_forecast(city_id, lat, lon, days=3, units='imperial', tz=None):
	props = await _fetch(city_id)
	forecasts = props.get('forecastGroup', {}).get('forecasts', [])

	def temp(period, kind):
		temps = period.get('temperatures', {}).get('temperature', [])
		return next((t['value']['en'] for t in temps if t.get('class', {}).get('en') == kind), None)

	def name_of(period):
		return period.get('period', {}).get('textForecastName', {}).get('en', '')

	out = []
	for i, f in enumerate(forecasts):
		if len(out) >= days:
			break
		name = name_of(f)
		if 'night' in name.lower():
			continue  # daily columns only need the daytime entries; night low is folded in below
		summary = f.get('abbreviatedForecast', {})
		condition = summary.get('textSummary', {}).get('en') or ''
		if name.lower() == 'today':
			name = datetime.now(tz or timezone.utc).strftime('%a')
		# The low is the night that follows THIS day. Late in the day EC's list
		# starts at 'Tonight', so pairing by position would be off by one.
		night = forecasts[i + 1] if i + 1 < len(forecasts) and 'night' in name_of(forecasts[i + 1]).lower() else {}
		lo = temp(night, 'low')
		out.append({
			'date': name[:3] if name else '--',
			'icon': _icon(summary.get('icon'), condition, lat, lon),
			'condition': condition,  # screens/extended_forecast.py wraps this
			'lo': _fmt_temp(lo, units).rstrip('°') if lo is not None else '--',
			'hi': _fmt_temp(temp(f, 'high'), units).rstrip('°'),
		})
	return out


if __name__ == '__main__':
	import asyncio
	print(json.dumps(asyncio.run(fetch_current_conditions('on-143', 43.6532, -79.3832)), indent=2))
