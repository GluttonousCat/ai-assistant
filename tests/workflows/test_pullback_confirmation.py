import numpy as np
import pytest

from workflows.quant.studies.pullback_confirmation import checks


@pytest.fixture
def bars():
    return np.array([
        [10.0, 10.2, 9.9, 10.1, 1.0],
        [10.1, 10.4, 10.0, 10.3, 1.1],
        [10.3, 11.0, 10.2, 10.9, 1.5],
        [10.8, 10.9, 10.5, 10.6, .8],
        [10.6, 10.7, 10.3, 10.5, .7],
        [10.5, 11.0, 10.4, 10.9, 1.2],
    ])


def test_retest_confirms_with_the_same_support_on_another_price_basis(bars):
    assert checks(bars) == "confirmed"
    bars[:, :4] *= .37
    assert checks(bars) == "confirmed"
    assert checks(bars[1:]) == "missing"


@pytest.mark.parametrize(("rows", "column", "value", "reason"), [
    (slice(3, 5), 4, 1.1, "volume_not_contracting"),
    (4, 2, 10.1, "support_broken"),
    (5, 2, 10.1, "support_broken"),
    (5, 3, 10.69, "no_price_progress"),
    (5, 4, .8, "no_price_progress"),
    (3, 4, np.nan, "missing"),
])
def test_rejects_broken_sequences(bars, rows, column, value, reason):
    bars[rows, column] = value
    assert checks(bars) == reason
