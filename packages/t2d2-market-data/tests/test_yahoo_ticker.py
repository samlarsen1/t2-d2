"""Tests for naming configured stocks the way Yahoo Finance does."""
from __future__ import annotations

import pytest
from t2d2_market_data.providers.yahoo import to_yahoo_ticker


@pytest.mark.parametrize(
    ("symbol", "t212_ticker", "market", "expected"),
    [
        ("KO", "KO_US_EQ", "us", "KO"),
        ("BRK_B", "BRK_B_US_EQ", "us", "BRK-B"),
        ("RKLB", "VACQ_US_EQ", "us", "RKLB"),  # the code still names the SPAC it listed through
        ("GSK", "GSKl_EQ", "uk", "GSK.L"),
        ("NG.", "NGl_EQ", "uk", "NG.L"),  # no double dot
        ("SIE", "SIEd_EQ", "europe", "SIE.DE"),
        ("MC", "MCp_EQ", "europe", "MC.PA"),
        ("AIR", "AIRp_EQ", "europe", "AIR.PA"),  # Airbus is listed in both Paris and Frankfurt
        ("AIR", "AIRd_EQ", "europe", "AIR.DE"),
        ("ASML", "ASMLa_EQ", "europe", "ASML.AS"),
        ("IBE", "IBEe_EQ", "europe", "IBE.MC"),
        ("ENI", "ENIm_EQ", "europe", "ENI.MI"),
        ("NESN", "NESNs_EQ", "europe", "NESN.SW"),
        ("ABI", "ABI_BE_EQ", "europe", "ABI.BR"),
        ("MC", "MC_US_EQ", "us", "MC"),  # Moelis in New York, not LVMH in Paris
    ],
)
def test_the_code_names_the_exchange(
    symbol: str, t212_ticker: str, market: str, expected: str
) -> None:
    assert to_yahoo_ticker(symbol, t212_ticker, market) == expected


@pytest.mark.parametrize(
    ("t212_ticker", "market", "expected"),
    [("ABC1_EQ", "uk", "ABC.L"), ("ABC_XX_EQ", "europe", "ABC.DE"), ("ABC", "us", "ABC")],
)
def test_the_market_decides_when_the_code_names_no_known_exchange(
    t212_ticker: str, market: str, expected: str
) -> None:
    assert to_yahoo_ticker("ABC", t212_ticker, market) == expected
