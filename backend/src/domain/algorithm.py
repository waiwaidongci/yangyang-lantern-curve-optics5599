"""Discover different-density folding geometries, then test neighborhood support."""
import numpy as np
from scipy.spatial.distance import cdist
from sklearn.cluster import OPTICS
from sklearn.preprocessing import RobustScaler

from src.domain.numeric import matrix, number


FIELDS = ("span_mm", "collapsed_mm", "arc_after_open_mm", "edge_offset_mm")
SEED = 21663
REF_LIMIT = 420
MIN_NEIGHBORS = 7
REACHABILITY_CEILING = 0.85


def evaluate(rows, params):
    measurements = matrix(rows, FIELDS)
    span, collapsed, arc, offset = measurements.T
    if np.any(arc < span) or np.any(collapsed > span):
        raise ValueError("Check paper geometry: the arc cannot be shorter than the span or the folded height exceed it.")
    values = np.column_stack((span, 100 * collapsed / span, 100 * (arc - span) / span, offset))
    ordered = np.array(sorted(range(len(rows)), key=lambda i: rows[i]["id"]))
    shuffled = np.random.default_rng(SEED).permutation(ordered)
    holdout = shuffled[::5]
    reference = np.delete(shuffled, np.s_[::5])[:REF_LIMIT]
    if len(np.unique(values[reference], axis=0)) < 2 * MIN_NEIGHBORS:
        raise ValueError("Collect more different folding signatures before estimating neighborhood structure.")

    scaled = RobustScaler().fit(values[reference]).transform(values)
    optics = OPTICS(
        min_samples=MIN_NEIGHBORS, max_eps=REACHABILITY_CEILING, min_cluster_size=0.11,
        cluster_method="xi", xi=params.xi,
    )
    optics.fit(scaled[reference])
    core_labels = sorted(
        (int(label) for label in set(optics.labels_) if label >= 0),
        key=lambda label: (
            np.median(values[reference[optics.labels_ == label], 0]),
            label,
        ),
    )
    if len(core_labels) < 2:
        raise ValueError("OPTICS did not separate multiple geometry families; check input or extraction settings.")

    support = []
    metadata = []
    for ordinal, label in enumerate(core_labels, 1):
        mask = optics.labels_ == label
        members = reference[mask]
        radius = max(0.075, float(np.quantile(optics.core_distances_[mask], 0.9) * 1.45))
        distances = cdist(scaled, scaled[members])
        nearest = distances.min(axis=1)
        support.append(nearest / radius)
        center = np.median(scaled[members], axis=0)
        exemplar = int(members[np.linalg.norm(scaled[members] - center, axis=1).argmin()])
        metadata.append({
            "fold_family": f"F{ordinal}", "fit_members": len(members), "radius": number(radius),
            "exemplar_id": rows[exemplar]["id"], "span_median_mm": number(np.median(span[members])),
        })
    ratios = np.column_stack(support)
    assignments = ratios.argmin(axis=1)
    deviations = ratios.min(axis=1)
    records = []
    for i, row in enumerate(rows):
        candidate_family = metadata[assignments[i]]
        on_family = deviations[i] <= 1.0
        records.append({
            "id": row["id"], "template_series": row["template_series"],
            "fold_family": candidate_family["fold_family"] if on_family else "unassigned",
            "closest_family": candidate_family["fold_family"], "family_exemplar_id": candidate_family["exemplar_id"],
            "is_exemplar": row["id"] == candidate_family["exemplar_id"],
            "edge_offset_mm": row["edge_offset_mm"], "arc_after_open_mm": row["arc_after_open_mm"],
            "support_ratio": number(deviations[i]), "review": not on_family,
        })
    return {
        "metrics": {
            "holdout_supported_share": number(np.mean(deviations[holdout] <= 1.0)),
            "optics_fit_noise_share": number(np.mean(optics.labels_ < 0)),
            "extracted_families": len(core_labels),
        },
        "diagnostics": {
            "fit_rows": len(reference), "holdout_rows": len(holdout), "seed": SEED, "xi": params.xi,
            "min_neighbors": MIN_NEIGHBORS, "reachability_ceiling": REACHABILITY_CEILING, "families": metadata,
        },
        "records": records,
    }
