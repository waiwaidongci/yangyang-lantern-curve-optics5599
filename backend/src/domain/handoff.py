"""Fill the paper rack with geometric references and edge remeasurements."""
from collections import Counter


def plan(records, capacity):
    exemplars = sorted(
        (row for row in records if row["is_exemplar"]),
        key=lambda row: (row["arc_after_open_mm"], row["id"]),
    )
    outliers = sorted(
        (row for row in records if row["review"]),
        key=lambda row: (-row["edge_offset_mm"], -row["support_ratio"], row["id"]),
    )
    selected = exemplars[:capacity]
    covered_series = Counter(row["template_series"] for row in selected)
    while outliers and len(selected) < capacity:
        index = min(range(len(outliers)), key=lambda i: covered_series[outliers[i]["template_series"]])
        row = outliers.pop(index)
        covered_series[row["template_series"]] += 1
        selected.append(row)
    items = [{
        "id": row["id"], "template_series": row["template_series"],
        "fold_family": row["closest_family"], "reference_id": row["family_exemplar_id"],
        "work": "remeasure_edge_curve" if row["review"] else "bring_family_reference",
    } for row in selected]
    return {
        "items": items, "capacity_unit": "paper_sample_rack_slots",
        "family_references_selected": min(capacity, len(exemplars)),
        "paper_series_covered": len(covered_series),
        "unselected_families": max(0, len(exemplars) - capacity),
        "remeasurements_waiting": len(outliers),
    }
