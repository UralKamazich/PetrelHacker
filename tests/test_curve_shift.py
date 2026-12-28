from __future__ import annotations

import json
import math

import pandas as pd
import pytest

from core.curve_shift import channel_columns, is_channel_column, same_grid_channels, shift_sleeve
from core.table_io import read_table


def _sleeve(well: str = "A", port: int = 1) -> pd.DataFrame:
    tops = [100.0, 101.0, 102.0, 103.0]
    return pd.DataFrame(
        {
            "Well": [well] * 4,
            "Port": [port] * 4,
            "TVDSS_PORT": [102.0] * 4,
            "Datum_Z": [50.0] * 4,
            "K": [1, 2, 3, 4],
            "TVD_top": tops,
            "TVD_base": [top + 1.0 for top in tops],
            "TVD_center": [top + 0.5 for top in tops],
            "TVDSS_top": tops,
            "TVDSS_base": [top + 1.0 for top in tops],
            "TVDSS_center": [top + 0.5 for top in tops],
            "Rel_TVD_top": [top - 102.0 for top in tops],
            "Depth_KB_top": [top + 50.0 for top in tops],
            "CellHeight": [1.0] * 4,
            "Poro": [0.1, 0.2, 0.3, 0.4],
            "Shmin": [600.0, 600.0, 650.0, 650.0],
            "Shmin_MPa": [60.0, 60.0, 65.0, 65.0],
        }
    )


def test_shift_resegments_sleeve_without_interpolation() -> None:
    shifted = shift_sleeve(_sleeve(), {"Shmin": 0.5})

    assert shifted["TVD_top"].tolist() == [100.0, 100.5, 101.0, 101.5, 102.0, 102.5, 103.0, 103.5]
    assert shifted["CellHeight"].tolist() == [0.5] * 8
    assert shifted["K"].tolist() == list(range(1, 9))
    # Unshifted channel keeps its own cells.
    assert shifted["Poro"].tolist() == [0.1, 0.1, 0.2, 0.2, 0.3, 0.3, 0.4, 0.4]
    # Shifted channel: value at z comes from z - 0.5; the top 0.5 m has no data.
    assert math.isnan(shifted["Shmin"].iloc[0])
    assert shifted["Shmin"].tolist()[1:] == [600.0, 600.0, 600.0, 600.0, 650.0, 650.0, 650.0]
    assert shifted["Shmin_MPa"].tolist() == [60.0, 60.0, 60.0, 60.0, 65.0, 65.0, 65.0, 65.0]
    assert shifted["Rel_TVD_top"].tolist()[1] == 100.5 - 102.0
    assert shifted["Depth_KB_top"].tolist()[1] == 100.5 + 50.0
    assert shifted["TVDSS_center"].tolist()[0] == 100.25


def test_shift_on_cell_boundaries_keeps_rows_and_moves_values_up() -> None:
    shifted = shift_sleeve(_sleeve(), {"Shmin": -1.0, "Shmin_MPa": -1.0})

    assert len(shifted) == 4
    assert shifted["Shmin"].tolist()[:3] == [600.0, 650.0, 650.0]
    assert math.isnan(shifted["Shmin"].iloc[3])
    assert shifted["Poro"].tolist() == [0.1, 0.2, 0.3, 0.4]


def test_same_grid_channels_are_detected_by_change_depths() -> None:
    rows = pd.concat([_sleeve()] * 1, ignore_index=True)
    tops = [100.0 + i * 0.5 for i in range(12)]
    rows = pd.DataFrame(
        {
            "TVD_top": tops,
            "TVD_base": [top + 0.5 for top in tops],
            "Shmin": [600, 601, 602, 603, 604, 605, 606, 607, 608, 609, 610, 611],
            "Shmin_MPa": [60.0, 60.1, 60.2, 60.3, 60.4, 60.5, 60.6, 60.7, 60.8, 60.9, 61.0, 61.1],
            "Poro": [0.1, 0.1, 0.2, 0.2, 0.3, 0.3, 0.1, 0.1, 0.2, 0.2, 0.3, 0.3],
        }
    )

    assert same_grid_channels(rows, "Shmin", ["Shmin", "Shmin_MPa", "Poro"]) == ["Shmin_MPa"]


def test_diagnostic_columns_move_with_their_property() -> None:
    rows = _sleeve().assign(Shmin_K=[7, 7, 8, 8], Shmin_TVD_center=[100.5, 100.5, 102.5, 102.5])
    columns = list(rows.columns)

    assert channel_columns(columns, "Shmin") == ["Shmin", "Shmin_K", "Shmin_TVD_center"]
    assert not is_channel_column("Shmin_K", columns, set())
    assert is_channel_column("Shmin", columns, set())
    shifted = shift_sleeve(rows, {name: 1.0 for name in channel_columns(columns, "Shmin")})
    assert shifted["Shmin_K"].tolist()[1:] == [7, 7, 8]
    assert shifted["Shmin_TVD_center"].tolist()[1:] == [101.5, 101.5, 103.5]


def _long_sleeve(well: str, port: int) -> pd.DataFrame:
    tops = [100.0 + i for i in range(8)]
    return pd.DataFrame(
        {
            "Well": [well] * 8,
            "Port": [port] * 8,
            "TVD_top": tops,
            "TVD_base": [top + 1.0 for top in tops],
            "CellHeight": [1.0] * 8,
            "Poro": [0.1, 0.1, 0.2, 0.2, 0.1, 0.1, 0.2, 0.2],
            "Shmin": [600.0 + i for i in range(8)],
            "Shmin_MPa": [60.0 + i / 10 for i in range(8)],
        }
    )


def test_save_curve_shift_writes_working_copy_and_log(tmp_path, monkeypatch) -> None:
    from web_backend import cli

    monkeypatch.setenv("PETRELHACKER_CURVE_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "extracted.xlsx"
    table = pd.concat([_long_sleeve("A", 1), _long_sleeve("A", 2), _long_sleeve("B", 1)], ignore_index=True)
    cli.export_xlsx(table, source)
    events = []
    monkeypatch.setattr(cli, "_emit", lambda event, **data: events.append({"event": event, **data}))

    cli.save_curve_shift({"sourcePath": str(source), "well": "A", "port": "1", "shifts": {"Shmin": 1.0}})
    first = events[-1]
    output = tmp_path / "extracted_shifted.xlsx"
    assert first["created"] is True
    assert first["outputPath"] == str(output)
    # Shmin_MPa is on the same model grid and is shifted together.
    assert first["channels"] == {"Shmin": 1.0, "Shmin_MPa": 1.0}

    # Second save, another port of the same well, goes into the same copy.
    cli.save_curve_shift({"sourcePath": str(output), "well": "A", "port": "2", "shifts": {"Shmin": -1.0}, "sameModel": False})
    assert events[-1]["created"] is False

    saved = read_table(output)
    a1 = saved[(saved["Well"] == "A") & (saved["Port"] == 1)]
    a2 = saved[(saved["Well"] == "A") & (saved["Port"] == 2)]
    b1 = saved[saved["Well"] == "B"]
    assert pd.isna(a1["Shmin"].iloc[0]) and a1["Shmin"].tolist()[1:] == [600.0 + i for i in range(7)]
    assert a1["Shmin_MPa"].tolist()[1:] == pytest.approx([60.0 + i / 10 for i in range(7)])
    assert a1["Poro"].tolist() == [0.1, 0.1, 0.2, 0.2, 0.1, 0.1, 0.2, 0.2]
    assert a2["Shmin"].tolist()[:7] == [601.0 + i for i in range(7)] and pd.isna(a2["Shmin"].iloc[7])
    assert a2["Shmin_MPa"].tolist() == pytest.approx([60.0 + i / 10 for i in range(8)])
    assert b1["Shmin"].tolist() == [600.0 + i for i in range(8)]
    assert read_table(source)["Shmin"].tolist() == table["Shmin"].tolist()

    log = json.loads((tmp_path / "extracted_shifted.shifts.json").read_text(encoding="utf-8"))
    assert log["totals"]["A / 1"] == {"Shmin": 1.0, "Shmin_MPa": 1.0}
    assert log["totals"]["A / 2"] == {"Shmin": -1.0}
    assert len(log["entries"]) == 2


def test_save_curve_shift_for_all_ports_of_a_well(tmp_path, monkeypatch) -> None:
    from web_backend import cli

    monkeypatch.setenv("PETRELHACKER_CURVE_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "t.xlsx"
    cli.export_xlsx(pd.concat([_sleeve("A", 1), _sleeve("A", 2)], ignore_index=True), source)
    events = []
    monkeypatch.setattr(cli, "_emit", lambda event, **data: events.append({"event": event, **data}))

    cli.save_curve_shift({"sourcePath": str(source), "well": "A", "scope": "well", "shifts": {"Poro": 0.5}})

    assert [(sleeve["port"], sleeve["rowsAfter"]) for sleeve in events[-1]["sleeves"]] == [("1", 8), ("2", 8)]
    with pytest.raises(ValueError, match="non-zero shift"):
        cli.save_curve_shift({"sourcePath": str(source), "well": "A", "port": "1", "shifts": {"Poro": 0}})
