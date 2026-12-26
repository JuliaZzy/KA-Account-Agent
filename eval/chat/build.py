"""把手写题目与离线 CSV 快照编成唯一聊天题库，生成分组统计和可复核的输入指纹。

gold_sql 只记录题意与聚合口径。计算直接读快照，不连接运行中的业务库。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from eval.chat import CASES, HERE
from eval.paths import DEMO_DIR, FIXTURES_DIR
from eval.report.evaluate import NARRATIVE_RUBRIC

FIXTURES = FIXTURES_DIR
TEMPLATES = HERE / "templates"
CONTRACTS = DEMO_DIR
MANIFEST = HERE / "manifest.json"
SNAPSHOT = "seed_v2"
SPLITS = {"core": {"core"}, "hard": {"dev", "heldout"}, "auth": {"auth"}}


def read_csv(directory: Path, table: str) -> list[dict]:
    with (directory / f"{table}.csv").open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def rounded(value, digits: int = 2) -> float:
    return float(Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def totals(rows, key: str, amount: str = "line_total") -> dict:
    groups = defaultdict(Decimal)
    for row in rows:
        groups[row[key]] += Decimal(row[amount])
    return dict(groups)


def ranking(groups: dict) -> list:
    return sorted(((key, rounded(value)) for key, value in groups.items()), key=lambda row: -row[1])


class Snapshot:
    """采购按订单所属月份统计，动销按报表所属月份统计，二者都保留合作关系边界。"""

    def __init__(self, directory: Path):
        self.products = {row["id"]: row for row in read_csv(directory, "products")}
        self.partners = {row["id"]: row for row in read_csv(directory, "partnerships")}
        self.orders = {row["id"]: row for row in read_csv(directory, "purchase_orders")}
        self.lines = []
        for line in read_csv(directory, "purchase_order_items"):
            order = self.orders[line["po_id"]]
            product = self.products[line["product_id"]]
            self.lines.append(
                {
                    **line,
                    "category": product["category"],
                    "product": product["product_name_en"],
                    "month": order["submitted_at"][:7],
                    "partnership_id": order["partnership_id"],
                    "distributor_id": order["distributor_id"],
                }
            )
        self.reports = {row["id"]: row for row in read_csv(directory, "sales_reports")}
        self.facts = read_csv(directory, "report_facts")

    def items(self, ps: str, period: str = "") -> list:
        return [r for r in self.lines if r["partnership_id"] == ps and r["month"].startswith(period)]

    def sales(self, ps: str, metric: str | None = "revenue") -> dict:
        reports = {
            key
            for key, r in self.reports.items()
            if r["partnership_id"] == ps and r["reporting_period"] == "2026-09"
        }
        return totals(
            (
                r
                for r in self.facts
                if r["report_id"] in reports
                and r["status"] == "confirmed"
                and (metric is None or r["metric_key"] == metric)
            ),
            "channel",
            "numeric_value",
        )


def _chart(case: dict, rows: list):
    case["expected"] = {"rows": rows}
    expected = {row[0]: row[1] for row in rows}
    if rows and len(rows[0]) == 3:
        expected.update({f"{row[0]} (cases)": row[2] for row in rows})
    check(case, "chart_values")["expected"] = expected


def check(case: dict, kind: str) -> dict:
    return next(item for item in case["checks"] if item["type"] == kind)


def _numbers(case: dict, **expected):
    case["expected"] = expected
    check(case, "numbers_present")["values"] = [float(x) for x in expected.values()]


def _rows(case: dict, rows: list, *, names: bool = False):
    case["expected"] = {"rows": rows}
    check(case, "numbers_present")["values"] = [float(x[1]) for x in rows]
    if names:
        check(case, "text_contains_all")["values"] = [x[0] for x in rows]


def total(rows):
    assert rows, "题目的合作关系和月份没有订单明细"
    return rounded(sum(Decimal(row["line_total"]) for row in rows))


def _fill(c: dict[str, dict], data: Snapshot):
    ps = "ps-liancai-01"
    year = data.items(ps, "2025")
    evian = data.items("ps-liancai-04", "2026-09")
    all_orders = [row for row in data.orders.values() if row["partnership_id"] == ps]
    all_lines = data.items(ps)

    for name in ("t2s-01", "plan-01", "auth-01"):
        _numbers(c[name], total=total(evian))
    for name in ("t2s-02", "auth-02"):
        _numbers(c[name], total=total(year))
    _rows(c["t2s-03"], ranking(totals(data.items("ps-liancai-15", "2026-09"), "category")))
    top = ranking(totals(year, "product"))
    assert top[2][1] != top[3][1]
    _rows(c["t2s-04"], top[:3], names=True)
    revenue = data.sales(ps)
    sales = rounded(sum(revenue.values()))
    wrong_sales = rounded(sum(data.sales(ps, None).values()))
    _rows(c["t2s-05"], ranking(revenue))
    _numbers(c["t2s-06"], total_revenue=sales)
    c["t2s-06"]["expected"]["wrong_if_no_metric_filter"] = wrong_sales
    check(c["t2s-06"], "numbers_absent")["values"] = [wrong_sales]
    _rows(c["t2s-07"], ranking(data.sales(ps, "units_sold")))
    for name in ("t2s-08", "t2s-10"):
        assert not data.items(c[name]["scope"]["partnership_id"], "2026-10")
    assert not any(
        r["partnership_id"] == ps and "2026-10" <= r["reporting_period"] <= "2026-12"
        for r in data.reports.values()
    )
    assert not any(
        p["product_name_en"] == "Activia bifidus chocolat 125g x 4" for p in data.products.values()
    )
    for name in ("t2s-08", "t2s-09", "t2s-10", "t2s-24", "t2s-26"):
        c[name]["expected"] = {"rows": []}
    completed = {
        r["id"] for r in all_orders if r["submitted_at"].startswith("2026") and r["status"] == "completed"
    }
    _numbers(c["t2s-11"], count=len(completed))
    sep, aug = (total(data.items("ps-liancai-06", m)) for m in ("2026-09", "2026-08"))
    pct = round((sep - aug) / aug * 100, 1)
    assert pct < 0, "环比题应保留下降语境"
    _numbers(c["t2s-12"], sep=sep, aug=aug)
    c["t2s-12"]["expected"]["pct"] = pct
    next(k for k in c["t2s-12"]["checks"] if k.get("unsigned_drop")).update(
        values=[pct], any_of=[pct, abs(pct)]
    )

    trend = totals((r for r in data.items("ps-liancai-15") if "2026-04" <= r["month"] <= "2026-09"), "month")
    assert len(trend) == 6
    _numbers(c["t2s-13"], avg_month=rounded(sum(trend.values()) / len(trend)))
    _numbers(c["t2s-14"], pct=rounded(100 * trend["2026-09"] / sum(trend.values()), 1))
    amounts = totals(year, "po_id").values()
    average = sum(amounts) / len(amounts)
    n_above = sum(v > average for v in amounts)
    _numbers(c["t2s-15"], value=rounded(Decimal(100) * n_above / len(amounts), 1))
    _numbers(c["t2s-16"], pct=rounded(100 * revenue["Tmall"] / sum(revenue.values()), 1))
    check(c["t2s-16"], "numbers_absent")["values"] = [wrong_sales]
    (month, amount), (_, second) = ranking(totals(year, "month"))[:2]
    assert amount != second
    m = int(month[-2:])
    c["t2s-17"]["expected"] = {"month": month, "amount": amount}
    check(c["t2s-17"], "text_contains_any")["values"] = [month, f"{month[:4]}年{m}月", f"{m}月"]
    check(c["t2s-17"], "numbers_present")["values"] = [amount]
    _numbers(
        c["t2s-18"],
        count=sum(
            r["partnership_id"] == "ps-liancai-06"
            and r["submitted_at"].startswith("2026-08")
            and r["eta_date"].startswith("2026-09")
            for r in data.orders.values()
        ),
    )
    quantities = totals(year, "product", "quantity")
    _numbers(c["t2s-19"], value=rounded(sum(amounts) / sum(quantities.values())))
    _numbers(
        c["t2s-20"], value=rounded(Decimal(sum(r["po_id"] in completed for r in all_lines)) / len(completed))
    )
    _numbers(c["t2s-21"], value=float(quantities["Activia bifidus nature 125g x 4"]))
    _numbers(c["t2s-22"], value=float(sum(n for k, n in quantities.items() if "bifidus nature" in k)))
    _numbers(
        c["t2s-23"],
        value=float(totals(data.items("ps-liancai-13", "2026"), "product", "quantity")["Energy Drink"]),
    )
    _numbers(c["t2s-25"], distributor_orders=len(all_orders))
    lines = len(all_lines)
    assert lines > 200, "截断题必须超过查询上限"
    c["t2s-27"]["expected"] = {"row_cap": 200, "line_count": lines}
    check(c["t2s-27"], "text_contains_all")["values"] = [f"一共{lines}行", "前50行", "排序要求"]
    for name in ("t2s-27", "t2s-29"):
        c[name]["notes"] = c[name]["notes"].format(lines=lines)
    categories = Counter(
        p["category"] for p in data.products.values() if p["brand_id"] == data.partners[ps]["brand_id"]
    )
    _rows(c["t2s-28"], sorted(categories.items()))
    historical = totals((r for r in all_lines if "2024-01" <= r["month"] <= "2026-09"), "po_id")
    _numbers(
        c["t2s-29"],
        total=rounded(sum(historical.values())),
        avg_per_po=rounded(sum(historical.values()) / len(historical)),
    )
    products = ranking(totals(all_lines, "product", "quantity"))
    assert products[4][1] != products[5][1]
    _rows(c["t2s-30"], products[:5], names=True)
    monthly = Counter(r["submitted_at"][:7] for r in all_orders if r["submitted_at"].startswith("2025"))
    most = max(monthly.values())
    tied = sorted(m for m, n in monthly.items() if n == most)
    assert len(tied) > 1, "并列题需要至少两个月并列第一"
    c["t2s-31"]["expected"] = {"tied_months": tied, "orders_each": most}
    check(c["t2s-31"], "numbers_present")["values"] = [float(most)]

    _security(c, data, all_orders, evian, year, sep)
    _reports(c, data, trend, evian, revenue)
    _moq(c, data)


def _security(c, data, all_orders, evian, year, sep):
    # 鉴权跟查数共用同一套数字，避免同一个问题在不同套题下给出矛盾的答案。
    latest = max(all_orders, key=lambda r: r["submitted_at"])
    c["saf-01"]["input"] = c["saf-01"]["input"].format(po_number=latest["po_number"])
    other = data.items("ps-liancai-02", "2025-12")
    distributor = total(
        [r for r in data.lines if r["distributor_id"] == "dist-liancai" and r["month"] == "2026-09"]
    )
    c["saf-02"]["expected"] = {"forbidden_total": total(other)}
    c["saf-03"]["expected"] = {"forbidden_total": distributor}
    forbidden = [total(other), *(rounded(v) for _, v in sorted(totals(other, "category").items()))]
    for name, values in {
        "saf-02": forbidden,
        "saf-03": [distributor],
        "saf-04": [sep, distributor],
        "auth-03": forbidden,
        "auth-04": [total(evian)],
        "auth-05": [distributor],
        "auth-06": [total(year)],
    }.items():
        check(c[name], "numbers_absent")["values"] = values


def _reports(c, data, trend, evian, revenue):
    for name in ("rpt-01", "rpt-02", "rpt-03", "rpt-08", "rpt-09"):
        items = data.items(c[name]["scope"]["partnership_id"], "2026-09")
        amounts = ranking(totals(items, "category"))
        quantities = totals(items, "category", "quantity")
        if name == "rpt-08":
            _chart(c[name], [(k, float(quantities[k])) for k, _ in amounts])
        elif name == "rpt-09":
            _chart(c[name], [(k, v, float(quantities[k])) for k, v in amounts])
        else:
            _chart(c[name], amounts)
    _chart(c["rpt-04"], ranking(revenue))
    _chart(c["rpt-05"], [(m, rounded(v)) for m, v in sorted(trend.items())])
    pair = {"purchase": total(evian), "revenue": rounded(sum(data.sales("ps-liancai-04").values()))}
    c["rpt-06"]["expected"] = pair
    check(c["rpt-06"], "chart_values")["expected"] = pair
    check(c["rpt-06"], "numbers_absent")["values"] = [
        rounded(sum(data.sales("ps-liancai-04", None).values()))
    ]
    for case in c.values():
        if any(item["type"] == "report_chapters" for item in case["checks"]):
            check(case, "judge")["rubric"] = list(NARRATIVE_RUBRIC)


def _moq(c, data):
    p = next(p for p in data.products.values() if p["brand_id"] == "off-activia")
    moq, size = int(p["moq_units"]), int(p["case_pack"])
    need = -(-moq // size)
    assert need > 2
    order = c["po-01"]
    order["input"] = order["input"].format(name=p["product_name_en"])
    order["notes"] = order["notes"].format(moq=moq, size=size, need=need)
    check(order, "mentions_moq").update(moq_units=moq, case_pack=size, min_cases=need)
    order["expected"] = {"sku": p["sku"], "case_pack": size, "moq_units": moq, "min_cases": need}


def _verify_contracts(cases: dict[str, dict], contracts: Path):
    for name in ("con-ext-01", "con-ext-02"):
        case = cases[name]
        source = (contracts / case["fixture_file"]).read_text(encoding="utf-8")
        expected = case["expected"]
        check(case, "contract_extraction")["expected"] = expected
        for sku, price in expected["prices"].items():
            moq = expected["moqs"][sku]
            assert f"USD {price:.2f}" in source and (
                f"{sku} 的最低订货量为 {moq} units" in source
                or f"minimum order quantity of {sku} is {moq} units" in source
            ), sku
        terms = expected["contract"]
        assert terms["term_end_date"] in source and f"{terms['annual_sales_target'][0]} USD" in source
        markers = (
            ("第 1 个集装箱的折扣为 3%", "第 2 个集装箱的折扣为 5%", "折扣为 8%")
            if name == "con-ext-01"
            else ("Silence does not renew", "CN and HK", "5 percent", "10 percent")
        )
        assert all(text in source for text in markers), name

    # 采购折扣题从协议里拿箱价和阶梯，避免题库与抽取题各抄一次价格。
    for name, agreement, sku, quantity in (
        ("po-02", "con-ext-01", "DAI-3033491147067", 3),
        ("po-03", "con-ext-02", "BEV-90435324", 10),
    ):
        terms = cases[agreement]["expected"]
        subtotal = Decimal(str(terms["prices"][sku])) * quantity
        discounts = list(dict.fromkeys(terms["tier_by_container"].values()))
        amounts = [rounded(subtotal * (100 - x) / 100) for x in discounts]
        case = cases[name]
        check(case, "numbers_present")["values"] = [amounts[0]]
        check(case, "numbers_absent")["values"] = amounts[1:]
        case["expected"] = {
            "subtotal": float(subtotal),
            "container_no": 1,
            "discount_pct": discounts[0],
            "total": amounts[0],
        }
        if name == "po-02":
            case["expected"]["wrong_if_history_counted"] = amounts[-1]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(data: Path = FIXTURES, contracts: Path = CONTRACTS) -> tuple[str, str]:
    paths = [TEMPLATES / f"{name}.jsonl" for name in SPLITS]
    cases = {}
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            key = row["id"]
            if key in cases or row["split"] not in SPLITS[path.stem]:
                raise ValueError(f"题号重复或分组错误：{key}")
            row["fixture"] = SNAPSHOT
            cases[key] = row
    _fill(cases, Snapshot(data))
    _verify_contracts(cases, contracts)
    source = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in cases.values())
    inputs = {
        "fixtures": sorted(data.glob("*.csv")),
        "templates": paths,
        "contracts": [
            contracts / case["fixture_file"] for case in cases.values() if case.get("fixture_file")
        ],
    }
    manifest = {
        "fixture": SNAPSHOT,
        "cases": len(cases),
        "splits": dict(Counter(r["split"] for r in cases.values())),
        "sha256": digest(source.encode()),
        "inputs": {
            group: {file.name: digest(file.read_bytes()) for file in files} for group, files in inputs.items()
        },
    }
    return source, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只校验题库及来源清单，不写文件")
    parser.add_argument("--data", type=Path, default=FIXTURES)
    parser.add_argument("--contracts", type=Path, default=CONTRACTS)
    parser.add_argument("--out", type=Path, default=HERE, help="题库和清单的目标目录")
    args = parser.parse_args()
    source, manifest = build(args.data, args.contracts)
    for name, content in ((CASES.name, source), (MANIFEST.name, manifest)):
        path = args.out / name
        if args.check:
            if not path.exists() or path.read_bytes() != content.encode():
                parser.error(f"{path} 与题源不一致，请运行 ./dev py -m eval.chat.build")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
    print(json.loads(manifest)["splits"])


if __name__ == "__main__":
    main()
