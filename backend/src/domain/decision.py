"""Handoff criterion for 纸灯罩折叠几何打样选样."""


RULE = {"metric": 'holdout_supported_share', "operator": '>=', "threshold": 0.70,
        "success_action": 'release_paperfold_rack_plan', "fallback_action": 'recheck_paperfold_geometry'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value >= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
