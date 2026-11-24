from workflows.quant.studies import resonance_swing_exit as study


def test_combined_account_selects_the_rule_independently_of_exchange_controls(monkeypatch):
    combined_leader, split_leader = study.RULES[:2]
    monkeypatch.setattr(study, "RULES", (combined_leader, split_leader))

    def point(net, drawdown=1, closed=20):
        return dict(net=net, drawdown=drawdown, closed=closed)

    trials = {
        "control": {"combined": point(2)},
        combined_leader.name: {"combined": point(9), "shanghai": point(-2, 4, 5), "shenzhen": point(5)},
        split_leader.name: {"combined": point(7), "shanghai": point(8), "shenzhen": point(8)},
    }
    assert study.select_for_portfolio(trials) == combined_leader
    trials[combined_leader.name]["combined"] = point(9, drawdown=3)
    assert study.select_for_portfolio(trials) == split_leader
