"""Sun altitude, good to a fraction of a degree (NOAA's approximation).

Only used to decide whether it's night, so no library is needed.
"""

import math


def sun_altitude_deg(lat_deg, lon_deg, unix_time):
    d = unix_time / 86400.0 + 2440587.5 - 2451545.0       # days since J2000
    g = math.radians((357.529 + 0.98560028 * d) % 360)     # mean anomaly
    q = (280.459 + 0.98564736 * d) % 360                   # mean longitude
    lam = math.radians(q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697374558 + 24.06570982441908 * d) % 24
    lst = math.radians((gmst * 15 + lon_deg) % 360)
    ha = lst - ra
    lat = math.radians(lat_deg)
    alt = math.asin(math.sin(lat) * math.sin(dec) + math.cos(lat) * math.cos(dec) * math.cos(ha))
    return math.degrees(alt)
