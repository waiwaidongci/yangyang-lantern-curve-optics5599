"""Input contract for 纸灯罩折叠几何打样选样."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-lantern-curve-optics'
TITLE = '纸灯罩折叠几何打样选样'
METHOD = 'OPTICS 可达性密度聚类'
TEAM = '弦月社区活动站四人纸样组，制作节庆纸灯罩的无灯源展示外壳'
WORKFLOW = '纸样员量折面展开宽度、压扁高度、弹回弧长和边缘偏差。固定半径会冲淡密排平折样，又容易丢掉几何分散的弧折样。疏漏直到合页拼接时才暴露。'
DOWNSTREAM = '把不同密度的几何家族和游离纸样交给拼接工位，按架位容量领用代表样或重新量弧。'
RESOURCE = 'lantern-paper-fold-profiles'
SAMPLE_FILE = 'xianyue-paperfold-S12.csv'
MIN_ROWS = 35


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    template_series: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    span_mm: float = Field(ge=20, le=900)
    collapsed_mm: float = Field(ge=1, le=300)
    arc_after_open_mm: float = Field(ge=20, le=1500)
    edge_offset_mm: float = Field(ge=0, le=50)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    xi: float = Field(0.07, ge=0.025, le=0.20)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
