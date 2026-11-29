from skills.trend.closing_review import sector_review


def sector(moves, weights):
    return sector_review("sector", [
        dict(name=str(i), move=m, weight=w, new_low=False if i else None)
        for i, (m, w) in enumerate(zip(moves, weights, strict=True))
    ])


def test_single_leader_changes_sign_when_removed():
    result = sector([2, -1, -1, -1, -1], [10, 1, 1, 1, 1])
    assert result["state"] == "单股撑盘"
    assert result["leader"] == "0" and result["ex_leader"] == -1
    assert result["history"] == 4


def test_two_leaders_and_incomplete_weights():
    moves = [3, 3, -1, -1, -1]
    assert sector(moves, [4, 4, 1, 1, 1])["state"] == "权重与多数背离"
    assert sector(moves, [4, None, 1, 1, 1])["weighted"] is None
    assert sector([-1] * 5, [1] * 5)["leader"] is None
