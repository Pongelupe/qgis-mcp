"""get_label_diagnostics against a stubbed qgis (no QGIS needed).

The render itself is QGIS's; what is tested here is what the handler makes of
the labeling results (counts, filters, the cap), which maps of a layout it
checks, and the settings it hands the renderer: the layout's export dpi, the
map item's size in pixels at that dpi, and the collect-unplaced flag on a copy
rather than on the project.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def label(layer_id, feature_id, text, unplaced=False, diagram=False):
    return SimpleNamespace(
        layerID=layer_id,
        featureId=feature_id,
        labelText=text,
        isUnplaced=unplaced,
        isDiagram=diagram,
    )


POSITIONS = [
    label("pois", 15, "Igreja São João Batista", unplaced=True),
    label("pois", 12, "Parque Florestal"),
    label("pois", 13, "Lagoa do Catiguá"),
    label("rivers", 188, "Rio do Peixe", unplaced=True),
    label("rivers", 3, "Rio Jacaré"),
    label("rivers", 3, "Rio Jacaré"),  # a line label repeated along the river
    label("pois", 99, "", diagram=True),
]


@pytest.fixture
def layout_mod(plugin_handlers, monkeypatch):
    layout = plugin_handlers.layout
    project = MagicMock()
    names = {"pois": "Atrativos", "rivers": "Hidrografia"}

    def map_layer(layer_id):
        if layer_id not in names:
            return None
        found = MagicMock()
        found.id.return_value = layer_id
        found.name.return_value = names[layer_id]
        return found

    project.instance.return_value.mapLayer.side_effect = map_layer
    monkeypatch.setattr(layout, "QgsProject", project)
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", project)
    return layout


@pytest.fixture
def server(plugin_handlers, layout_mod):
    class Server(layout_mod.LayoutHandlers, plugin_handlers.base.HandlerBase):
        pass

    srv = Server()
    srv.iface = MagicMock()
    srv.rendered = []
    srv.deadlines = []
    srv.positions = {}  # settings -> label positions; POSITIONS for any other

    def render(settings, deadline):
        srv.rendered.append(settings)
        srv.deadlines.append(deadline)
        return SimpleNamespace(allLabels=lambda: list(srv.positions.get(settings, POSITIONS)))

    srv._render_labeling_results = render
    return srv


@pytest.fixture
def canvas_settings(layout_mod, monkeypatch):
    settings = MagicMock()
    settings.outputDpi.return_value = 96
    monkeypatch.setattr(layout_mod, "QgsMapSettings", MagicMock(return_value=settings))
    return settings


def test_counts_and_unplaced_labels_per_layer(server, canvas_settings):
    result = server.get_label_diagnostics()

    assert result["source"] == "canvas"
    assert result["placed"] == 4  # the repeated river label counts twice
    assert result["unplaced"] == 2
    assert result["layers"] == [
        {"layer_id": "pois", "name": "Atrativos", "placed": 2, "unplaced": 1},
        {"layer_id": "rivers", "name": "Hidrografia", "placed": 2, "unplaced": 1},
    ]
    assert result["unplaced_labels"] == [
        {"layer_id": "pois", "feature_id": 15, "text": "Igreja São João Batista"},
        {"layer_id": "rivers", "feature_id": 188, "text": "Rio do Peixe"},
    ]
    assert "placed_labels" not in result
    assert result["truncated"] is False


def test_collect_unplaced_is_set_on_the_copy_not_the_project(server, canvas_settings, layout_mod):
    server.get_label_diagnostics()

    engine = canvas_settings.labelingEngineSettings.return_value
    engine.setFlag.assert_called_once_with(layout_mod.LABELING_COLLECT_UNPLACED, True)
    canvas_settings.setLabelingEngineSettings.assert_called_once_with(engine)
    layout_mod.QgsProject.instance.return_value.setLabelingEngineSettings.assert_not_called()
    assert server.rendered == [canvas_settings]


def test_canvas_renders_at_96_dpi_unless_told(server, canvas_settings):
    server.get_label_diagnostics()
    canvas_settings.setOutputDpi.assert_called_with(96)
    server.get_label_diagnostics(dpi=300)
    canvas_settings.setOutputDpi.assert_called_with(300)


def test_layer_ids_filter_the_report(server, canvas_settings):
    result = server.get_label_diagnostics(layer_ids=["rivers"])

    assert [c["layer_id"] for c in result["layers"]] == ["rivers"]
    assert result["unplaced"] == 1
    assert result["unplaced_labels"][0]["text"] == "Rio do Peixe"


def test_an_unknown_layer_id_is_refused(server, canvas_settings, plugin_handlers):
    with pytest.raises(plugin_handlers.base.LayerNotFound):
        server.get_label_diagnostics(layer_ids=["nope"])
    assert server.rendered == []


def test_include_placed_lists_them_and_limit_caps_each_list(server, canvas_settings):
    result = server.get_label_diagnostics(include_placed=True, limit=1)

    assert len(result["unplaced_labels"]) == 1
    assert len(result["placed_labels"]) == 1
    assert result["truncated"] is True
    assert result["placed"] == 4  # counts are not capped


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": True},
        {"limit": 2.5},
        {"dpi": 0},
        {"dpi": -72},
        {"dpi": "300"},
        {"map_item_id": "Mapa principal"},  # without layout_name
    ],
)
def test_bad_parameters_are_command_errors(server, canvas_settings, plugin_handlers, kwargs):
    with pytest.raises(plugin_handlers.layout.CommandError):
        server.get_label_diagnostics(**kwargs)
    assert server.rendered == []


class FakeMapItem(MagicMock):
    """Stands in for QgsLayoutItemMap in the handler's isinstance check."""


def map_item(item_id, width_mm, height_mm):
    """A map item whose render settings report the dpi they were asked for."""
    item = FakeMapItem()
    item.id.return_value = item_id
    item.sizeWithUnits.return_value = (width_mm, height_mm)
    settings = MagicMock(name=f"settings[{item_id}]")
    settings.outputDpi.side_effect = lambda: item.mapSettings.call_args[0][2]
    item.mapSettings.return_value = settings
    return item


@pytest.fixture
def a2_layout(layout_mod, monkeypatch):
    """The Oliveira A2 layout: three map items, exported at 300 dpi.

    Listed in the layout's own item order, where the main map comes last.
    """
    maps = {
        "Detalhe da sede": map_item("Detalhe da sede", 118.0, 128.0),
        "Localização": map_item("Localização", 118.0, 78.0),
        "Mapa principal": map_item("Mapa principal", 437.0, 288.0),
    }
    layout = MagicMock()
    layout.items.return_value = [MagicMock(), *maps.values()]  # a non-map item first
    context = layout.renderContext.return_value
    context.dpi.return_value = 300
    context.measurementConverter.return_value.convert.side_effect = lambda size, unit: (
        SimpleNamespace(width=lambda: size[0], height=lambda: size[1])
    )
    project = layout_mod.QgsProject.instance.return_value
    project.layoutManager.return_value.layoutByName.return_value = layout
    monkeypatch.setattr(layout_mod, "QgsLayoutItemMap", FakeMapItem)
    monkeypatch.setattr(layout_mod, "QSizeF", lambda w, h: (w, h))
    return SimpleNamespace(layout=layout, maps=maps)


def test_every_map_of_the_layout_is_checked_by_default(server, a2_layout):
    main = a2_layout.maps["Mapa principal"]
    server.positions = {
        a2_layout.maps["Detalhe da sede"].mapSettings.return_value: [label("pois", 1, "Matriz")],
        a2_layout.maps["Localização"].mapSettings.return_value: [],
    }

    result = server.get_label_diagnostics(layout_name="Mapa Oliveira A2")

    assert result["source"] == "layout"
    assert result["layout"] == "Mapa Oliveira A2"
    assert [m["map_item"] for m in result["maps"]] == [
        "Detalhe da sede",
        "Localização",
        "Mapa principal",
    ]
    by_id = {m["map_item"]: m for m in result["maps"]}
    assert by_id["Detalhe da sede"]["unplaced"] == 0
    assert by_id["Localização"]["placed"] == 0
    assert by_id["Mapa principal"]["unplaced"] == 2  # the one the first-map default missed
    assert result["placed"] == 1 + 0 + 4
    assert result["unplaced"] == 2
    assert result["truncated"] is False
    assert main.mapSettings.return_value in server.rendered


def test_a_named_map_item_is_the_only_one_checked(server, a2_layout):
    result = server.get_label_diagnostics(
        layout_name="Mapa Oliveira A2", map_item_id="Mapa principal"
    )

    assert [m["map_item"] for m in result["maps"]] == ["Mapa principal"]
    assert server.rendered == [a2_layout.maps["Mapa principal"].mapSettings.return_value]


def test_an_unknown_map_item_is_refused(server, a2_layout, plugin_handlers):
    with pytest.raises(plugin_handlers.layout.CommandError, match="Map item not found"):
        server.get_label_diagnostics(layout_name="Mapa Oliveira A2", map_item_id="Nope")
    assert server.rendered == []


def test_layout_maps_render_at_the_layout_export_dpi(server, a2_layout):
    result = server.get_label_diagnostics(layout_name="Mapa Oliveira A2")

    main = a2_layout.maps["Mapa principal"]
    _, size_px, dpi, include_layer_settings = main.mapSettings.call_args[0]
    assert dpi == 300
    assert size_px == (round(437 / 25.4 * 300), round(288 / 25.4 * 300))  # 5161 x 3402
    assert include_layer_settings is True
    assert all(m["dpi"] == 300 for m in result["maps"])


def test_layout_dpi_can_be_overridden(server, a2_layout):
    result = server.get_label_diagnostics(
        layout_name="Mapa Oliveira A2", map_item_id="Mapa principal", dpi=72
    )

    _, size_px, dpi, _ = a2_layout.maps["Mapa principal"].mapSettings.call_args[0]
    assert dpi == 72
    assert size_px == (round(437 / 25.4 * 72), round(288 / 25.4 * 72))
    assert result["maps"][0]["dpi"] == 72


def test_layout_maps_drop_the_vector_output_flag(server, a2_layout, layout_mod):
    server.get_label_diagnostics(layout_name="Mapa Oliveira A2", map_item_id="Mapa principal")

    settings = a2_layout.maps["Mapa principal"].mapSettings.return_value
    settings.setFlag.assert_called_once_with(layout_mod.MAP_FORCE_VECTOR_OUTPUT, False)


def test_all_maps_share_one_time_budget(server, a2_layout):
    before = time.monotonic()
    server.get_label_diagnostics(layout_name="Mapa Oliveira A2")

    assert len(server.deadlines) == 3
    assert len(set(server.deadlines)) == 1  # one deadline, not 55s per map
    assert server.deadlines[0] <= before + server._LABEL_DIAGNOSTICS_TIMEOUT + 1


def test_a_spent_budget_refuses_before_rendering(plugin_handlers, layout_mod, monkeypatch):
    job = MagicMock()
    monkeypatch.setattr(layout_mod, "QgsMapRendererParallelJob", job)
    with pytest.raises(layout_mod.CommandError, match="timed out"):
        layout_mod.LayoutHandlers()._render_labeling_results(MagicMock(), time.monotonic() - 1)
    job.assert_not_called()


def test_a_layout_without_a_map_item_is_refused(server, a2_layout, plugin_handlers):
    a2_layout.layout.items.return_value = []
    with pytest.raises(plugin_handlers.layout.CommandError, match="no map item"):
        server.get_label_diagnostics(layout_name="Mapa Oliveira A2")
