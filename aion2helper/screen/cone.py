"""Reads which way your camera looks from the bright view cone on the minimap.

The game doesn't send it over the network. The minimap draws it: a lighter wedge from your
character, edged by two sharp bright lines about 100-125 degrees apart. Same method as other
AION 2 cube radars (which report a median error under 3 degrees): for every degree, how bright
a ray from the centre stays along its whole length (a low percentile, so icons and roads
crossing it don't count); the two edges are the strongest pair of rays the right angle apart,
and the view is the line between them, on the lighter side.

Plain Python, no numpy, so the capture helper can run it under the system Python.
Angles here: degrees, 0 = screen right, 90 = screen down (image coordinates).
"""
from __future__ import annotations

import math

EDGE_GAP = (95, 130)        # degrees between the cone's two edges
RAY = (0.30, 0.95)          # sample each ray between these fractions of the radius
SAMPLES = 16                # points per ray
PERCENTILE = 0.35           # a ray is as bright as its 35th-percentile point
MIN_CONTRAST = 10.0         # edge rays must beat the median ray by this much luma


def read_cone(luma, cx: float, cy: float, radius: float):
    """luma(x, y) -> 0..255. Returns (view_deg, score) or None if no cone is visible."""
    strength = []
    for deg in range(360):
        a = math.radians(deg)
        ca, sa = math.cos(a), math.sin(a)
        vals = []
        for i in range(SAMPLES):
            r = radius * (RAY[0] + (RAY[1] - RAY[0]) * i / (SAMPLES - 1))
            vals.append(luma(cx + ca * r, cy + sa * r))
        vals.sort()
        strength.append(vals[int(PERCENTILE * (SAMPLES - 1))])
    # a thin edge line: brighter than the rays a few degrees either side
    line = [strength[d] - (max(strength[(d - 4) % 360], strength[(d + 4) % 360])) * 0.5
            - (min(strength[(d - 4) % 360], strength[(d + 4) % 360])) * 0.5 for d in range(360)]
    median = sorted(strength)[180]
    best = None
    peaks = [d for d in range(360) if line[d] >= line[(d - 1) % 360] and line[d] >= line[(d + 1) % 360]
             and strength[d] - median >= MIN_CONTRAST]
    for i, a in enumerate(peaks):
        for b in peaks[i + 1:]:
            gap = (b - a) % 360
            for lo, span in ((a, gap), (b, 360 - gap)):
                if EDGE_GAP[0] <= span <= EDGE_GAP[1]:
                    inside = sum(strength[(lo + k) % 360] for k in range(5, span - 4)) / max(1, span - 9)
                    outside = (sum(strength) - sum(strength[(lo + k) % 360] for k in range(span + 1))) / max(1, 359 - span)
                    score = line[a] + line[b] + (inside - outside)
                    if inside > outside and (best is None or score > best[1]):
                        best = ((lo + span / 2) % 360, score)
    return best
