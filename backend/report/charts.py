"""一张查询绑一张图。模型只选图型和列，坐标轴和 series 由代码按查回的行填。

规划只写问题。角色在这里打：品类饼图、期间趋势或产品柱状。没有列角色就不调用模型。
选出的列不在结果里，或角色不合法，整张丢掉，不走 code.fix。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from ..text2sql.text2sql import no_matching_records
from .analyze import column_kinds, value_kind
from .metrics import period_from_message, uses_purchase_orders

ChartRole = Literal["pie_category", "trend", "bar", "bar_category"]

_PERIOD_AXIS = re.compile(
    r"^(?:20\d{2})(?:-(?:0[1-9]|1[0-2])|年(?:0?[1-9]|1[0-2])月?)$"
)
_PRODUCT_COLS = (
    "product_name", "productname", "product_sku", "sku", "item_name", "goods_name",
    "产品名称", "产品",
)
_CATEGORY_MARKERS = ("category", "品类", "分类")
_PIE_MARKERS = ("饼", "占比")
_TREND_MARKERS = (
    "近六", "近五", "近半", "六个报告期", "五个报告期",
    "按月", "按报告期", "各月", "趋势",
)
_BAR_MARKERS = ("柱状", "条形", "对比")


@dataclass(frozen=True)
class ChartDecision:
    dataset_id: str
    section_id: str
    question: str
    role: ChartRole
    status: str
    reason: str = ""
    period: str | None = None
    chart_id: str = ""
    title: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "section_id": self.section_id,
            "question": self.question,
            "role": self.role,
            "status": self.status,
            "reason": self.reason,
            "period": self.period,
            "chart_id": self.chart_id,
            "title": self.title,
            "note": self.note,
        }


def wants_category_pie(message: str) -> bool:
    text = message or ""
    has_category = any(marker in text for marker in ("品类", "分类"))
    has_pie = any(marker in text for marker in _PIE_MARKERS)
    return has_category and has_pie


def _has_category(text: str) -> bool:
    folded = text.casefold()
    return any(marker in text or marker in folded for marker in _CATEGORY_MARKERS)


def _explicit_role(text: str) -> ChartRole | None:
    """这一段文字自己点名的图型。品类但没点名图型时不在这里决定。"""
    if wants_category_pie(text):
        return "pie_category"
    if any(marker in text for marker in _BAR_MARKERS):
        return "bar_category" if _has_category(text) else "bar"
    if any(marker in text for marker in _TREND_MARKERS):
        return "trend"
    return None


def chart_role(question: str, message: str = "") -> ChartRole:
    """这一问自己写了图型就用它。用户原话里的图型只改品类题；产品题保持原来的柱状。"""
    question = question or ""
    chosen = _explicit_role(question)
    if chosen is not None:
        return chosen
    if _has_category(question):
        from_message = _explicit_role(message or "")
        if from_message in {"bar", "bar_category"}:
            return "bar_category"
        return "pie_category"
    return "bar"


def period_label(period: str | None) -> str:
    if not period or "-" not in period:
        return ""
    year, month = period.split("-", 1)
    try:
        return f"{int(year)}年{int(month)}月"
    except ValueError:
        return ""


def pie_category_question(message: str) -> str:
    period = period_from_message(message)
    when = period_label(period) or "最近一个报告期"
    if uses_purchase_orders(message):
        return f"{when}各品类的采购金额和采购箱数分别是多少？"
    return f"{when}各品类已确认的销售额分别是多少？"


def decision_period(question: str, message: str) -> str | None:
    return period_from_message(question) or period_from_message(message)


def single_row_to_long(columns: list[str], row: dict[str, Any]) -> list[dict[str, Any]] | None:
    """一行里的多个同单位数字转成 name/value，才能画对比柱。单位不同就返回 None。"""
    numeric: list[str] = []
    for column in columns:
        value = row.get(column)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            if value not in (None, ""):
                return None
            continue
        numeric.append(column)
    if len(numeric) < 2:
        return None
    units = {_measure_unit(column) for column in numeric}
    if "count" in units and "money" in units:
        return None
    return [{"name": column, "value": row[column]} for column in numeric]


def _measure_unit(name: str) -> str:
    folded = name.casefold()
    count = any(marker in folded or marker in name for marker in ("qty", "quantity", "case", "箱", "count", "boxes"))
    money = any(marker in folded or marker in name for marker in ("amount", "total", "revenue", "金额", "sales", "price", "额"))
    if count and not money:
        return "count"
    if money and not count:
        return "money"
    return "number"


def skip_reason(role: ChartRole, rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    """Why this dataset should not go to the chart model. None means draw it."""
    if no_matching_records(rows) or not column_kinds(rows):
        return "no_data"
    if role in ("pie_category", "bar_category") and category_column(rows, columns) is None:
        return "bad_dimension"
    if role == "trend" and time_column(rows, columns) is None:
        return "bad_dimension"
    return None


def skip_note(role: ChartRole, reason: str, period: str | None) -> str:
    label = period_label(period) or "该期间"
    if reason == "no_data":
        if role == "pie_category":
            return f"{label}没有匹配的记录，未生成品类饼图"
        return f"{label}没有匹配的记录，未生成图表"
    if reason == "no_column_roles":
        return "查询结果没有列角色，未生成图表"
    if reason == "bad_dimension":
        return "查询结果的维度对不上，未生成该图"
    return "未生成图表"


_DRAWABLE_MEASURES = ("measure:amount", "measure:count")
_PALETTE = ("#4A6FA5", "#9067A3", "#48A18C", "#D48A6A", "#8A8F98")


def binding_preflight(role: ChartRole, column_roles: dict[str, str]) -> str | None:
    """模型调用之前就能决定不画的原因。None 表示可以让模型选列。"""
    if not column_roles:
        return "no_column_roles"
    roles = set(column_roles.values())
    if role in ("pie_category", "bar_category") and "dimension:category" not in roles:
        if "dimension:status" in roles:
            return "类别列不能是状态列"
        return "bad_dimension"
    if role == "trend" and "dimension:time" not in roles:
        return "bad_dimension"
    if role == "bar" and not _bar_can_draw(column_roles):
        return "bad_dimension"
    if not any(item in roles for item in _DRAWABLE_MEASURES):
        return "bad_dimension"
    return None


def _bar_can_draw(column_roles: dict[str, str]) -> bool:
    if any(item in ("dimension:product", "dimension:category") for item in column_roles.values()):
        return True
    return _same_measure_group(column_roles, minimum=2) is not None


def _same_measure_group(column_roles: dict[str, str], minimum: int) -> str | None:
    for measure in _DRAWABLE_MEASURES:
        names = [name for name, role in column_roles.items() if role == measure]
        if len(names) >= minimum:
            return measure
    return None


def parse_chart_binding(raw: Any) -> dict[str, Any] | None:
    """模型输出的第一张绑定。value_col 和 value_cols 都收成值列列表。"""
    charts = raw.get("charts") if isinstance(raw, dict) else None
    if not isinstance(charts, list) or not charts or not isinstance(charts[0], dict):
        return None
    item = charts[0]
    names: list[str] = []
    raw_cols = item.get("value_cols")
    if isinstance(raw_cols, list):
        names.extend(str(name).strip() for name in raw_cols if str(name).strip())
    single = str(item.get("value_col") or "").strip()
    if single and single not in names:
        names.append(single)
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    return {
        "type": str(item.get("type") or "").strip(),
        "title": title[:120],
        "subtitle": str(item.get("subtitle") or "").strip()[:120],
        "category_col": str(item.get("category_col") or "").strip(),
        "value_cols": names,
    }


def binding_error(
    role: ChartRole, message: str, binding: dict[str, Any],
    columns: list[str], column_roles: dict[str, str], rows: list[dict[str, Any]],
) -> str | None:
    """绑定不合法时的一句原因。合法则返回 None，随后用行里的数字填图。"""
    kind = _chart_type({"type": binding.get("type")})
    if kind not in _allowed_types(role, message):
        return f"图型 {binding.get('type') or '（空）'} 不能用于这一问"
    category = str(binding.get("category_col") or "")
    value_cols = [str(name) for name in binding.get("value_cols") or []]
    if not value_cols:
        return "没有选出值列"
    known = set(columns) | set(column_roles)
    missing = [name for name in ([category] if category else []) + value_cols if name not in known]
    if missing:
        return "选出的列不在查询结果里：" + "、".join(missing)
    if category:
        category_role = column_roles.get(category) or ""
        if category_role == "dimension:status":
            return f"类别列不能是状态列，你选了 {category}"
        if role == "bar" and category_role not in ("dimension:product", "dimension:category"):
            return f"类别列 {category} 的角色是 {category_role or '未标注'}，柱状图要的是产品或品类"
        expected = _expected_dimension(role)
        if expected and category_role != expected:
            return f"类别列 {category} 的角色是 {category_role or '未标注'}，这一问要的是 {expected}"
    else:
        if role != "bar" or len(rows) != 1:
            return "这一问需要类别列"
        measure = _same_measure_group({name: column_roles.get(name, "") for name in value_cols}, minimum=2)
        if measure is None or len(value_cols) < 2:
            return "没有类别列时，值列必须是至少两个相同角色的金额列或数量列"
    if kind == "pie" and len(value_cols) != 1:
        return "饼图只能有一个值列"
    for name in value_cols:
        value_role = column_roles.get(name) or ""
        if value_role == "measure:ratio":
            return f"值列必须是金额或数量，你选了 {name}，它的角色是 measure:ratio"
        if value_role not in _DRAWABLE_MEASURES:
            return f"值列 {name} 的角色是 {value_role or '未标注'}，必须是金额或数量"
    if not category:
        roles = {column_roles.get(name) for name in value_cols}
        if len(roles) != 1:
            return "同一张图的值列必须是同一种角色"
    for name in value_cols:
        if any(_number(row.get(name)) is None for row in rows if isinstance(row, dict)):
            return f"值列 {name} 含有非数字"
    return None


def _expected_dimension(role: ChartRole) -> str | None:
    if role in ("pie_category", "bar_category"):
        return "dimension:category"
    if role == "trend":
        return "dimension:time"
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def chart_from_rows(binding: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """用绑定的列填一份 ECharts option。数字只来自这些行。"""
    kind = _chart_type({"type": binding.get("type")})
    category = str(binding.get("category_col") or "")
    value_cols = [str(name) for name in binding.get("value_cols") or []]
    if category:
        labels = ["" if row.get(category) is None else str(row.get(category)) for row in rows]
        if kind == "pie":
            column = value_cols[0]
            data = []
            for index, row in enumerate(rows):
                data.append({
                    "name": labels[index],
                    "value": _number(row.get(column)),
                    "itemStyle": {"color": _PALETTE[index % len(_PALETTE)]},
                })
            option: dict[str, Any] = {"series": [{"type": "pie", "name": column, "data": data}]}
        else:
            series_type = "line" if kind == "line" else "bar"
            series = []
            for index, column in enumerate(value_cols):
                series.append({
                    "type": series_type,
                    "name": column,
                    "data": [_number(row.get(column)) for row in rows],
                    "itemStyle": {"color": _PALETTE[index % len(_PALETTE)]},
                })
            if kind == "horizontal_bar":
                option = {
                    "yAxis": {"type": "category", "data": labels},
                    "xAxis": {"type": "value"},
                    "series": series,
                }
            else:
                option = {
                    "xAxis": {"type": "category", "data": labels},
                    "yAxis": {"type": "value"},
                    "series": series,
                }
    else:
        row = rows[0]
        option = {
            "xAxis": {"type": "category", "data": value_cols},
            "yAxis": {"type": "value"},
            "series": [{
                "type": "bar",
                "data": [
                    {"value": _number(row.get(column)), "itemStyle": {"color": _PALETTE[index % len(_PALETTE)]}}
                    for index, column in enumerate(value_cols)
                ],
            }],
        }
    return {
        "title": binding["title"],
        "subtitle": binding.get("subtitle") or "",
        "type": kind,
        "echarts_option": option,
    }


def chart_user_hint(role: ChartRole, message: str) -> str:
    if role == "bar_category":
        return "按这一次查询结果画一张品类柱状图。横轴必须是查询结果里的品类。金额和箱数分成两个系列。不要画成饼图。最多一张。"
    if role == "pie_category":
        return "按这一次查询结果画一张品类饼图。扇区名称必须是查询结果里的品类，不要用产品名称。最多一张。"
    if role == "trend":
        return "按这一次查询结果画一张按期间的趋势图（折线或柱状）。横轴必须是查询结果里的期间。最多一张。"
    if wants_category_pie(message):
        return "按这一次查询结果画一张柱状或折线图。用户要的是品类饼图，这一组结果不要画成饼图。最多一张。"
    return "按这一次查询结果画一张图。最多一张。"


def category_column(rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    names = _column_names(rows, columns)
    for name in names:
        folded = name.casefold()
        if any(marker in folded or marker in name for marker in _CATEGORY_MARKERS):
            return name
    kinds = {item["name"]: item["kind"] for item in column_kinds(rows)}
    text_cols = [
        name for name in names
        if kinds.get(name) == "text" and not _is_product_column(name)
    ]
    if len(text_cols) == 1:
        return text_cols[0]
    return None


def time_column(rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    names = _column_names(rows, columns)
    kinds = {item["name"]: item["kind"] for item in column_kinds(rows)}
    for name in names:
        if kinds.get(name) == "time":
            return name
        values = [row.get(name) for row in rows if isinstance(row, dict) and row.get(name) is not None]
        if values and all(_looks_like_period(value) for value in values):
            return name
        if value_kind(name, values) == "time":
            return name
    return None


def validate_chart(
    chart: dict[str, Any], *, role: ChartRole, message: str,
    rows: list[dict[str, Any]], columns: list[str],
) -> str | None:
    """None when the drawing matches the bound rows; otherwise a drop reason."""
    kind = _chart_type(chart)
    allowed = _allowed_types(role, message)
    if kind not in allowed:
        return "bad_dimension"
    labels = _chart_labels(chart)
    if not labels:
        return "bad_dimension"
    if role in ("pie_category", "bar_category"):
        column = category_column(rows, columns)
        if column is None:
            return "bad_dimension"
        known = _labels_in_column(rows, column)
        if not known or not all(_covered(label, known) for label in labels):
            return "bad_dimension"
        return None
    if role == "trend":
        if not all(_looks_like_period(label) for label in labels):
            return "bad_dimension"
        column = time_column(rows, columns)
        known = _labels_in_column(rows, column) if column else set()
        if known and not all(_covered(label, known) for label in labels):
            return "bad_dimension"
        return None
    known = _all_text_labels(rows, columns)
    if known and not all(_covered(label, known) for label in labels):
        return "bad_dimension"
    return None


def _allowed_types(role: ChartRole, message: str) -> set[str]:
    if role == "pie_category":
        return {"pie"}
    if role == "bar_category":
        return {"bar", "horizontal_bar"}
    if role == "trend":
        return {"line", "bar"}
    allowed = {"bar", "horizontal_bar", "line"}
    if not wants_category_pie(message):
        allowed.add("pie")
    return allowed


def _chart_type(chart: dict[str, Any]) -> str:
    raw = str(chart.get("type") or "").strip().casefold().replace("-", "_")
    if raw in {"horizontalbar", "horizontal_bar"}:
        return "horizontal_bar"
    option = chart.get("echarts_option") if isinstance(chart.get("echarts_option"), dict) else {}
    series = option.get("series") if isinstance(option, dict) else None
    first = series[0] if isinstance(series, list) and series else series
    if not raw and isinstance(first, dict):
        raw = str(first.get("type") or "").strip().casefold().replace("-", "_")
        if raw in {"horizontalbar", "horizontal_bar"}:
            return "horizontal_bar"
    return raw


def _chart_labels(chart: dict[str, Any]) -> list[str]:
    option = chart.get("echarts_option") if isinstance(chart.get("echarts_option"), dict) else {}
    names: list[str] = []
    series = option.get("series") or []
    items = series if isinstance(series, list) else [series] if isinstance(series, dict) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        data = item.get("data") or []
        if not isinstance(data, list):
            continue
        for point in data:
            if isinstance(point, dict) and point.get("name") not in (None, ""):
                names.append(str(point["name"]).strip())
    for axis_key in ("xAxis", "yAxis"):
        axis = option.get(axis_key)
        axes = axis if isinstance(axis, list) else [axis] if isinstance(axis, dict) else []
        for ax in axes:
            if not isinstance(ax, dict):
                continue
            data = ax.get("data")
            if not isinstance(data, list):
                continue
            for value in data:
                if value is None or isinstance(value, (int, float, dict, bool)):
                    continue
                text = str(value).strip()
                if text:
                    names.append(text)
    return names


def _column_names(rows: list[dict[str, Any]], columns: list[str]) -> list[str]:
    names = [str(name) for name in columns or [] if str(name)]
    if names:
        return names
    seen: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in row:
            text = str(key)
            if text not in seen:
                seen.append(text)
    return seen


def _is_product_column(name: str) -> bool:
    folded = name.casefold().replace(" ", "_")
    if any(marker in folded or marker in name for marker in _CATEGORY_MARKERS):
        return False
    return folded in _PRODUCT_COLS or name in _PRODUCT_COLS or folded.endswith("_sku")


def _labels_in_column(rows: list[dict[str, Any]], name: str) -> set[str]:
    labels: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get(name)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text:
            labels.add(text)
    return labels


def _all_text_labels(rows: list[dict[str, Any]], columns: list[str]) -> set[str]:
    labels: set[str] = set()
    for name in _column_names(rows, columns):
        labels.update(_labels_in_column(rows, name))
    return labels


def _norm(value: str) -> str:
    return " ".join(value.split()).casefold()


def _covered(label: str, known: set[str]) -> bool:
    needle = _norm(label)
    if not needle:
        return False
    for item in known:
        hay = _norm(item)
        if needle == hay or needle in hay or hay in needle:
            return True
    return False


def _looks_like_period(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    compact = text.replace(" ", "")
    return bool(_PERIOD_AXIS.match(compact))
