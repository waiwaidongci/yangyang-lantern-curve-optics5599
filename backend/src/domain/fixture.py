"""Generate compact, broad and intermediate folding geometry families."""
import numpy as np


CENTERS = ((210.0, 19.0, 239.0, 1.3), (282.0, 41.0, 354.0, 2.2), (403.0, 95.0, 605.0, 4.6))
SPREADS = ((2.0, 0.65, 2.5, 0.15), (7.0, 2.0, 9.0, 0.34), (18.0, 6.1, 28.5, 0.58))


def sample_rows():
    rng = np.random.default_rng(25381)
    rows = []
    for i in range(180):
        pattern = int(rng.choice(3, p=(0.43, 0.27, 0.30)))
        sample = rng.normal(CENTERS[pattern], SPREADS[pattern])
        if i % 33 == 28:
            sample = rng.normal((359.0, 57.0, 516.0, 7.6), (7.5, 3, 6.7, 0.49))
        span, collapsed, arc, offset = map(float, sample)
        rows.append({
            "id": f"xy-fold-{i + 1:03d}", "template_series": f"XY-{i % 6 + 1}",
            "span_mm": round(span, 3), "collapsed_mm": round(collapsed, 3),
            "arc_after_open_mm": round(arc, 3), "edge_offset_mm": round(offset, 3),
        })
    return rows
