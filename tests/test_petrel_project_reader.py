from __future__ import annotations

import pytest

from core.petrel_model_metadata import PetrelProjectNode, resolve_petrel_property_paths
from core.petrel_project_reader import PetrelProjectReader
from core.resqml_reader import GridInfo, PropertyInfo


def _reader_with_selected_grid(properties: list[PropertyInfo], selected_uuid: str) -> PetrelProjectReader:
    reader = PetrelProjectReader.__new__(PetrelProjectReader)
    reader._properties = properties
    reader._selected_grid_uuid = selected_uuid
    reader._grids = [GridInfo(0, "Selected", selected_uuid, 10, 20, 30)]
    return reader


def test_selected_petrel_grid_does_not_fall_back_to_other_grid_properties() -> None:
    reader = _reader_with_selected_grid(
        [PropertyInfo(0, "PORO", "property-1", supporting_grid_uuid="grid-1")],
        "grid-empty",
    )

    assert reader.list_properties() == []


def test_unscoped_petrel_properties_remain_available_for_legacy_projects() -> None:
    prop = PropertyInfo(0, "PORO", "property-1")
    reader = _reader_with_selected_grid([prop], "grid-1")

    assert reader.list_properties() == [prop]


def test_same_shape_different_grid_cannot_supply_cached_values():
    reader = PetrelProjectReader("model.pet")
    reader._grids = [GridInfo(0, "Geo", "a", 3, 4, 5), GridInfo(1, "Results", "b", 3, 4, 5)]
    a = PropertyInfo(0, "PORO", "one", supporting_grid_uuid="a", shape=(5, 4, 3))
    b = PropertyInfo(1, "PORO", "two", supporting_grid_uuid="b", shape=(5, 4, 3))
    reader._properties = [a, b, PropertyInfo(2, "Unlinked", "other", shape=(5, 4, 3))]
    reader._native_property_readers["one"] = object()
    reader._selected_grid_uuid = "a"
    assert reader.list_properties() == [a]
    reader._selected_grid_uuid = "b"
    assert reader.list_properties() == [b]
    with pytest.raises(ValueError, match="selected grid"):
        reader._native_property_reader("one", required=False)


def test_wrong_layer_count_does_not_fall_back_to_incompatible_cube():
    reader = _reader_with_selected_grid(
        [PropertyInfo(0, "PORO", "p", supporting_grid_uuid="a", shape=(31, 20, 10))], "a"
    )
    assert reader.list_properties() == []


def test_identical_grid_names_get_distinct_display_paths_without_renaming():
    reader = PetrelProjectReader("model.pet")
    reader._grids = [GridInfo(i, "results.GRID", str(i), 3, 4, 5) for i in range(2)]
    reader._grid_parents = {"0": "Case A", "1": "Case B"}
    grids = [reader.grid_to_dict(grid) for grid in reader.list_grids()]
    assert [g["title"] for g in grids] == ["results.GRID", "results.GRID"]
    assert [g["displayTitle"] for g in grids] == ["Case A / results.GRID", "Case B / results.GRID"]


def test_petrel_names_take_priority_over_resqml_aliases():
    reader = PetrelProjectReader("model.pet")
    reader._grids = [GridInfo(0, "Geo", "://Petrel/a", 3, 4, 5)]
    reader._properties = [PropertyInfo(0, "PORO", "://Petrel/b", supporting_grid_uuid="://Petrel/a")]
    reader._model_names = {"://petrel/a": "Geo", "://petrel/b": "PORO"}
    reader._apply_companion_metadata(
        [GridInfo(0, "alias", "://Petrel/a", 3, 4, 5)],
        [PropertyInfo(0, "alias", "://Petrel/b", supporting_grid_uuid="a")],
    )
    assert reader.list_grids()[0].title == "Geo"
    assert reader.list_properties()[0].title == "PORO"


def test_resolves_petrel_property_folder_path_from_project_stubs() -> None:
    root_uuid = "00000000-0000-0000-0000-000000000001"
    grid_uuid = "00000000-0000-0000-0000-000000000002"
    folder_1_uuid = "00000000-0000-0000-0000-000000000003"
    folder_2_uuid = "00000000-0000-0000-0000-000000000004"
    folder_3_uuid = "00000000-0000-0000-0000-000000000005"
    property_uuid = "00000000-0000-0000-0000-000000000006"
    nodes = {
        grid_uuid: PetrelProjectNode(grid_uuid, root_uuid, "Grid"),
        folder_1_uuid: PetrelProjectNode(folder_1_uuid, grid_uuid, "Properties"),
        folder_2_uuid: PetrelProjectNode(folder_2_uuid, folder_1_uuid, "Geomechanical properties"),
        folder_3_uuid: PetrelProjectNode(folder_3_uuid, folder_2_uuid, "Elastic Isotropic"),
        property_uuid: PetrelProjectNode(property_uuid, folder_3_uuid, "YOUNGMOD"),
    }

    result = resolve_petrel_property_paths(nodes, [property_uuid], [grid_uuid])

    assert result[property_uuid].title == "YOUNGMOD"
    assert result[property_uuid].grid_uuid == grid_uuid
    assert result[property_uuid].folder_path == (
        "Geomechanical properties",
        "Elastic Isotropic",
    )
