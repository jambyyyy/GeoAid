"""Nearest-evacuation-center routing for the evacuation map (Haversine).

Pure Python (no Django imports) so it can be unit-tested on its own.
views.py loads the evacuation centers from the database and calls
`find_nearest_centers_haversine()`.

How it works
------------
The Haversine formula gives the great-circle ("straight-line") distance in
km between two latitude/longitude points. Every evacuation center is
measured from the start point and the list is sorted nearest first. Road
conditions are NOT part of this calculation; views.py removes centers
whose road is flooded / impassable / blocked before calling it.
"""

import math

EARTH_RADIUS_KM = 6371.0088

# Average travel speed used to turn kilometres into an ETA.
AVG_SPEED_KMH = 25.0


def haversine_km(lat1, lng1, lat2, lng2):
    """Great-circle distance in km between two lat/lng points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def find_nearest_centers_haversine(start_lat, start_lng, centers, start_node="resident_start"):
    """Ranks evacuation centers by great-circle (Haversine) distance from a
    start point, nearest first.

    `centers` is a list of (node, lat, lng). Returns:

        [{"center": <node>, "cost": float, "distance_km": float,
          "minutes": int, "nodes": [start, node], "edges": [<one leg>]}, ...]

    The path is a single straight leg from the start to the center, and
    distance_km is the straight-line distance.
    """
    results = []
    for node, lat, lng in centers:
        if lat is None or lng is None:
            continue
        km = haversine_km(start_lat, start_lng, lat, lng)
        results.append({
            "center": node,
            "cost": round(km, 3),
            "distance_km": round(km, 2),
            "minutes": max(1, round(km / AVG_SPEED_KMH * 60)),
            "nodes": [start_node, node],
            "edges": [{
                "to": node,
                "weight": km,
                "distance_km": km,
                "travel_km": km,
                "condition": "straight_line",
                "segment_id": None,
                "kind": "haversine",
            }],
        })
    results.sort(key=lambda r: r["cost"])
    return results