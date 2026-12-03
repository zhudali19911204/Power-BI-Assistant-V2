import pytest

from backend.analysis_scope import format_saved_scope, scope_markdown
from tests.test_analysis import Provider, plan, result, send
from tests.test_analysis import setup as setup

OLD_SCOPE = (
    "2022–2026 年，按 'Dim_Plant'[Company Code] 与年份（'Dim_Calendar'[年]）分组的类别费用表；"
    "金额=实际金额度量 [ACT.Amount]（SUM(Fact_PE_Act[Amount(KCNY)])，单位 KCNY）。"
    "类别取值口径：Depreciation、License、Personnel、Low Value Assets、Hospitality、Travel 取 'Dim_Cost Element'[Class 2]；"
    "External Testing 取 'Dim_Cost Element'[Class 3]，并以代表词 Service_Testing 所在组补全全部原值："
    "Service_Testing、Material_LVA、Partner_Hospitality、Partner_Travelling、Depreciation、License、Personnel；"
    "Other External Services 取 [Class 3] 的 Service_Technical、Service_Consulting、Service_Commercial；"
    "Maintenance 取 [Cost Element] 的 K500、K600、K505001；"
    "Spare Parts 取 [Cost Element] 的 K501、K505（文本编号保持原文）。"
    "按约定 C1：Depreciation 类别不筛选 'Dim_Cost Center'[Active]（全选），其余类别筛选 Active=\"Yes\""
    "（该字段实际取值为 Yes/No，已核实）。"
)


def test_scope_outline_streams_and_round_trips_as_markdown(setup, monkeypatch):
    app, client, conv = setup
    scope = (
        "时间范围：2022–2026 年\n分组维度：公司代码、年份\n指标与单位：[ACT.Amount]，单位 KCNY\n"
        "类别映射：\nMaintenance：[Cost Element] 取 K500、K600、K505001\nSpare Parts：[Cost Element] 取 K501、K505\n"
        '筛选规则：\n一般规则：Active="Yes"\n折旧例外：Depreciation 保留所有成本中心'
    )
    expected = (
        "### 分析口径\n\n- **时间范围** 2022–2026 年\n- **分组维度** 公司代码、年份\n"
        "- **指标与单位** [ACT.Amount]，单位 KCNY\n\n#### 类别映射\n\n"
        "- **Maintenance** [Cost Element] 取 K500、K600、K505001\n- **Spare Parts** [Cost Element] 取 K501、K505\n\n"
        '#### 筛选规则\n\n- **一般规则** Active="Yes"\n- **折旧例外** Depreciation 保留所有成本中心\n\n'
    )
    provider = Provider([plan(scope=scope), "实际总额为 125。[Q1]"])
    monkeypatch.setattr(app.state.settings, "provider", lambda: provider)
    monkeypatch.setattr(app.state.chat.analysis, "execute", lambda *args: result())
    events = send(client, conv)
    assert events[-1]["type"] == "done"
    deltas = [event["text"] for event in events if event["type"] == "delta"]
    assert deltas[0] == expected
    saved = client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    assert saved["content"] == "".join(deltas)
    assert saved["analysis"][0]["scope"] == scope
    assert expected in client.get(f"/api/conversations/{conv['id']}/export").text


def test_old_scope_paragraph_gets_one_item_per_rule_on_read(setup):
    app, client, conv = setup
    conclusion = "### 结论\n\n这是一段结论。保留该段；以及 [Q1]。"
    original = "### 分析口径\n\n" + OLD_SCOPE + "\n\n" + conclusion
    for role in ("user", "assistant"):
        app.state.db.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (role, conv["id"], role, original, "complete", "2026-01-01"),
        )
    user, reply = client.get(f"/api/conversations/{conv['id']}/messages").json()
    assert user["content"] == original
    items = [line for line in reply["content"].splitlines() if line.startswith("- ")]
    assert len(items) == 8
    assert items[0].startswith("- 2022–2026") and "[Company Code]" in items[0]
    assert "[ACT.Amount]（SUM(Fact_PE_Act[Amount(KCNY)])，单位 KCNY）" in items[1]
    assert items[2].startswith("- **类别取值口径** Depreciation、License、Personnel")
    assert (
        "Service_Testing、Material_LVA、Partner_Hospitality、Partner_Travelling、Depreciation、License、Personnel"
        in items[3]
    )
    assert items[4].startswith("- Other External Services")
    assert "K505001" in items[5]
    assert "K501、K505" in items[6]
    assert items[7].startswith("- **按约定 C1**")
    assert 'Active="Yes"（该字段实际取值为 Yes/No，已核实）' in items[7]
    assert reply["content"].endswith("\n\n" + conclusion)
    assert reply["content"] in client.get(f"/api/conversations/{conv['id']}/export").text
    assert app.state.db.one("SELECT content FROM messages WHERE id='assistant'")["content"] == original


def test_only_top_level_separators_split_legacy_scope():
    scope = """Use 'Cost; Center'[A]];B] and `Net;Total`; keep FORMAT(2.5, "0;0") (including A; B). Filter: “001;002”."""
    assert scope_markdown(scope).splitlines() == [
        "- Use 'Cost; Center'[A]];B] and `Net;Total`;",
        '- keep FORMAT(2.5, "0;0") (including A; B).',
        "- **Filter** “001;002”.",
    ]


@pytest.mark.parametrize(
    "scope",
    [
        "All sales",
        "First sentence. Second sentence.\n\n- `[Net]`\n- Units",
        "| A | B |\n|---|---|\n| 1 | 2 |",
        "指标与单位：SUM(\n    '实际'[金额]\n)",
    ],
)
def test_short_and_already_formatted_scopes_are_preserved(scope):
    content = f"### Analysis scope\n\n{scope}\n\nTotal is 125. [Q1]"
    assert scope_markdown(scope) == scope
    assert format_saved_scope(content, [{"scope": scope}]) == content
