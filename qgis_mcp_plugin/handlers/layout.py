"""Handlers for print layouts, layout items and atlas export."""

import os
import time
from typing import ClassVar

from qgis.core import (
    QgsLayoutExporter,
    QgsLayoutItemMap,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsPrintLayout,
    QgsProject,
)
from qgis.PyQt.QtCore import QEventLoop, QSize, QSizeF, QTimer
from qgis.PyQt.QtGui import QColor

from ..compat import (
    LABELING_COLLECT_UNPLACED,
    LAYOUT_MILLIMETERS,
    LAYOUT_SUCCESS,
    MAP_FORCE_VECTOR_OUTPUT,
    RENDER_UNIT_POINTS,
)
from ..errors import CommandError
from ..registry import command


class LayoutHandlers:
    """Print layouts, layout items and atlas export."""

    @command
    def list_layouts(self, **kwargs):
        manager = QgsProject.instance().layoutManager()
        layouts = []
        for layout in manager.layouts():
            layouts.append(
                {
                    "name": layout.name(),
                    "page_count": layout.pageCollection().pageCount(),
                }
            )
        return {"layouts": layouts, "count": len(layouts)}

    # format -> (QgsLayoutExporter settings class, exporter method). Named
    # rather than referenced so the attribute lookup happens on the running
    # QGIS, as elsewhere in the plugin; the accepted list is the table's keys.
    _LAYOUT_EXPORTS: ClassVar[dict] = dict(
        {"pdf": ("PdfExportSettings", "exportToPdf"), "svg": ("SvgExportSettings", "exportToSvg")},
        **dict.fromkeys(
            ("png", "jpg", "jpeg", "tif", "tiff", "bmp"),
            ("ImageExportSettings", "exportToImage"),
        ),
    )

    @command
    def export_layout(self, layout_name, path, format="pdf", dpi=300, **kwargs):
        layout = self._get_layout(layout_name)
        exporter = QgsLayoutExporter(layout)
        settings_name, method = self._pick(self._LAYOUT_EXPORTS, format.lower(), "format")
        settings = getattr(QgsLayoutExporter, settings_name)()
        settings.dpi = dpi
        result = getattr(exporter, method)(path, settings)

        if result != LAYOUT_SUCCESS:
            reason = exporter.errorMessage()
            detail = f": {reason}" if reason else ""
            raise CommandError(f"Export failed with code: {result}{detail}")

        return {"ok": True, "path": path}

    @command
    def create_layout(self, name, **kwargs):
        """Create a new print layout."""
        project = QgsProject.instance()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName(name)
        # addLayout refuses a duplicate name; ignoring that sent every later
        # item call to the existing layout of that name.
        if not project.layoutManager().addLayout(layout):
            raise CommandError(f"Could not add layout '{name}' (a layout with that name exists?)")
        return {"ok": True, "name": name}

    @command
    def add_layout_map(self, layout_name, x, y, width, height, **kwargs):
        """Add a map item to a print layout."""
        layout = self._get_layout(layout_name)
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(QgsLayoutPoint(x, y))
        map_item.attemptResize(QgsLayoutSize(width, height))
        map_item.zoomToExtent(self.iface.mapCanvas().extent())
        layout.addLayoutItem(map_item)
        return {"ok": True}

    def _get_layout(self, layout_name):
        """Get a print layout by name or raise."""
        layout = QgsProject.instance().layoutManager().layoutByName(layout_name)
        if not layout:
            raise CommandError(f"Layout not found: {layout_name}")
        return layout

    def _find_layout_map(self, layout, map_item_id=None):
        """The map item with id/uuid *map_item_id*, else the first map item.

        An explicit id that matches nothing raises: falling back to the first
        map linked the legend or scale bar to a map the caller did not name.
        """
        maps = [it for it in layout.items() if isinstance(it, QgsLayoutItemMap)]
        if map_item_id:
            for m in maps:
                if m.id() == map_item_id or m.uuid() == map_item_id:
                    return m
            raise CommandError(f"Map item not found in layout: {map_item_id}")
        return maps[0] if maps else None

    # One budget for the whole call (every map of a layout), below the MCP tool's
    # 60s socket timeout so the plugin fails first, with a real message.
    _LABEL_DIAGNOSTICS_TIMEOUT = 55  # seconds
    # The canvas has no export resolution; render_map renders it at 96 dpi too.
    _CANVAS_LABEL_DPI = 96

    @command
    def get_label_diagnostics(
        self,
        layout_name=None,
        map_item_id=None,
        dpi=None,
        layer_ids=None,
        include_placed=False,
        limit=100,
        **kwargs,
    ):
        """Which labels QGIS placed and which it dropped, on the canvas or a layout.

        The engine drops a label that collides with another label or an obstacle
        without saying so. With CollectUnplacedLabels set on a *copy* of the map
        settings, the labeling results keep those labels, flagged isUnplaced. The
        project and the canvas are left untouched.

        Placement depends on the output resolution: a label placed at 72 dpi can be
        dropped at 300. A layout map is therefore checked at the layout's export
        resolution unless *dpi* says otherwise.

        Without *map_item_id* every map item of the layout is checked: "the first
        map" follows the layout's internal item order, which is not the main map
        in general, and a dropped label in any of them is missing from the export.
        """
        if dpi is not None and (
            isinstance(dpi, bool) or not isinstance(dpi, (int, float)) or dpi <= 0
        ):
            raise CommandError(f"dpi must be a number above 0, got {dpi!r}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise CommandError(f"limit must be a whole number above 0, got {limit!r}")
        if map_item_id and not layout_name:
            raise CommandError("map_item_id needs layout_name: canvas diagnostics take no map item")
        wanted = None
        if layer_ids:
            # An unknown id raises here instead of silently filtering everything out.
            wanted = {self._layer(layer_id).id() for layer_id in layer_ids}
        deadline = time.monotonic() + self._LABEL_DIAGNOSTICS_TIMEOUT

        def diagnose(settings):
            engine = settings.labelingEngineSettings()
            engine.setFlag(LABELING_COLLECT_UNPLACED, True)
            settings.setLabelingEngineSettings(engine)
            results = self._render_labeling_results(settings, deadline)
            return self._summarize_labels(results.allLabels(), wanted, include_placed, limit)

        if not layout_name:
            settings = self._canvas_label_settings(dpi)
            return dict({"source": "canvas", "dpi": settings.outputDpi()}, **diagnose(settings))

        layout = self._get_layout(layout_name)
        if map_item_id:
            map_items = [self._find_layout_map(layout, map_item_id)]
        else:
            map_items = sorted(
                (it for it in layout.items() if isinstance(it, QgsLayoutItemMap)),
                key=lambda it: it.id() or it.uuid(),
            )
        if not map_items:
            raise CommandError(f"Layout '{layout_name}' has no map item")
        maps = []
        for map_item in map_items:
            settings = self._layout_map_label_settings(layout, map_item, dpi)
            maps.append(
                dict(
                    {"map_item": map_item.id() or map_item.uuid(), "dpi": settings.outputDpi()},
                    **diagnose(settings),
                )
            )
        return {
            "source": "layout",
            "layout": layout_name,
            "placed": sum(m["placed"] for m in maps),
            "unplaced": sum(m["unplaced"] for m in maps),
            "truncated": any(m["truncated"] for m in maps),
            "maps": maps,
        }

    @staticmethod
    def _layout_map_label_settings(layout, map_item, dpi):
        """The map item's own render settings at *dpi* (default: the layout's export dpi)."""
        context = layout.renderContext()
        dpi = dpi or context.dpi()
        size_mm = context.measurementConverter().convert(
            map_item.sizeWithUnits(), LAYOUT_MILLIMETERS
        )
        size_px = QSizeF(
            max(1, round(size_mm.width() / 25.4 * dpi)),
            max(1, round(size_mm.height() / 25.4 * dpi)),
        )
        settings = map_item.mapSettings(map_item.extent(), size_px, dpi, True)
        # Vector output only changes how the map is drawn, not where labels go.
        settings.setFlag(MAP_FORCE_VECTOR_OUTPUT, False)
        return settings

    def _canvas_label_settings(self, dpi):
        """A copy of what the canvas shows, at *dpi* (default 96, like render_map)."""
        canvas = self.iface.mapCanvas()
        settings = QgsMapSettings(canvas.mapSettings())
        settings.setExtent(canvas.extent())
        settings.setOutputSize(QSize(canvas.width(), canvas.height()))
        # The canvas's settings carry the screen's pixel ratio (2 on a HiDPI screen).
        settings.setDevicePixelRatio(1)
        settings.setOutputDpi(dpi or self._CANVAS_LABEL_DPI)
        return settings

    def _render_labeling_results(self, settings, deadline):
        """Render *settings* once, by *deadline* (time.monotonic), and return the labeling results."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CommandError(
                f"Label diagnostics timed out after {self._LABEL_DIAGNOSTICS_TIMEOUT}s"
            )
        job = QgsMapRendererParallelJob(settings)
        loop = QEventLoop()
        timed_out = []
        job.finished.connect(loop.quit)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: (timed_out.append(True), loop.quit()))
        timer.start(int(remaining * 1000))
        job.start()
        if job.isActive():
            loop.exec()
        timer.stop()
        if timed_out:
            job.cancelWithoutBlocking()
            job.waitForFinished()
            raise CommandError(
                f"Label diagnostics timed out after {self._LABEL_DIAGNOSTICS_TIMEOUT}s"
            )
        results = job.takeLabelingResults()
        if results is None:
            raise CommandError("QGIS returned no labeling results for this render")
        return results

    @staticmethod
    def _summarize_labels(positions, wanted, include_placed, limit):
        """Per-layer placed/unplaced counts, plus the labels themselves (capped at *limit*).

        Counts are label positions: a line label QGIS repeats along a road counts
        once per repetition. Diagram positions are left out, they are not labels.
        """
        project = QgsProject.instance()
        counts = {}
        labels = {"unplaced": [], "placed": []}
        for pos in positions:
            if getattr(pos, "isDiagram", False):
                continue
            layer_id = pos.layerID
            if wanted is not None and layer_id not in wanted:
                continue
            state = "unplaced" if pos.isUnplaced else "placed"
            if layer_id not in counts:
                layer = project.mapLayer(layer_id)
                counts[layer_id] = {
                    "layer_id": layer_id,
                    "name": layer.name() if layer is not None else None,
                    "placed": 0,
                    "unplaced": 0,
                }
            counts[layer_id][state] += 1
            if state == "unplaced" or include_placed:
                labels[state].append(
                    {"layer_id": layer_id, "feature_id": pos.featureId, "text": pos.labelText}
                )

        def key(label):
            return (label["layer_id"], label["feature_id"], label["text"] or "")

        result = {
            "placed": sum(c["placed"] for c in counts.values()),
            "unplaced": sum(c["unplaced"] for c in counts.values()),
            "layers": sorted(counts.values(), key=lambda c: (c["name"] or "", c["layer_id"])),
            "unplaced_labels": sorted(labels["unplaced"], key=key)[:limit],
        }
        truncated = len(labels["unplaced"]) > limit
        if include_placed:
            result["placed_labels"] = sorted(labels["placed"], key=key)[:limit]
            truncated = truncated or len(labels["placed"]) > limit
        result["truncated"] = truncated
        return result

    @command
    def get_layout_info(self, layout_name, **kwargs):
        """List items in a print layout (type, id, position, size)."""
        layout = self._get_layout(layout_name)
        items = []
        for item in layout.items():
            if not hasattr(item, "uuid"):
                continue
            try:
                pos = item.positionWithUnits()
                size = item.sizeWithUnits()
                x, y = pos.x(), pos.y()
                w, h = size.width(), size.height()
            except Exception:
                x = y = w = h = None
            items.append(
                {
                    "id": item.id(),
                    "uuid": item.uuid(),
                    "type": type(item).__name__,
                    "x": x,
                    "y": y,
                    "width": w,
                    "height": h,
                }
            )
        return {
            "layout": layout_name,
            "items": items,
            "count": len(items),
            "page_count": layout.pageCollection().pageCount(),
        }

    @staticmethod
    def _style_label(label, color, font_size):
        """Set a layout label's colour and size through the current API.

        QGIS 4 deprecates setFontColor()/font()/setFont() on QgsLayoutItemLabel
        in favour of a QgsTextFormat, and each call logs a DeprecationWarning
        with a traceback into the user's QGIS log. setTextFormat() arrived in
        3.24, below the plugin's 3.28 minimum, but the old path is kept as a
        fallback rather than assuming: a missing method here would take out
        every layout label.
        """
        text_format = getattr(label, "textFormat", None)
        if text_format is not None and hasattr(label, "setTextFormat"):
            fmt = text_format()
            fmt.setColor(QColor(color))
            fmt.setSize(float(font_size))
            fmt.setSizeUnit(RENDER_UNIT_POINTS)
            label.setTextFormat(fmt)
            return
        label.setFontColor(QColor(color))
        font = label.font()
        font.setPointSize(int(font_size))
        label.setFont(font)

    @command
    def add_layout_label(
        self,
        layout_name,
        text,
        x=10,
        y=10,
        width=100,
        height=20,
        font_size=12,
        color="#000000",
        **kwargs,
    ):
        """Add a text label to a print layout. Supports [% expression %] in text."""
        from qgis.core import QgsLayoutItemLabel

        layout = self._get_layout(layout_name)
        label = QgsLayoutItemLabel(layout)
        label.setText(text)
        self._style_label(label, color, font_size)
        layout.addLayoutItem(label)
        label.attemptMove(QgsLayoutPoint(x, y))
        label.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": label.uuid()}

    @command
    def add_layout_legend(
        self,
        layout_name,
        map_item_id=None,
        x=10,
        y=10,
        width=80,
        height=100,
        title="Legend",
        **kwargs,
    ):
        """Add a legend to a print layout, linked to a map item."""
        from qgis.core import QgsLayoutItemLegend

        layout = self._get_layout(layout_name)
        legend = QgsLayoutItemLegend(layout)
        legend.setTitle(title)
        map_item = self._find_layout_map(layout, map_item_id)
        if map_item:
            legend.setLinkedMap(map_item)
        layout.addLayoutItem(legend)
        legend.attemptMove(QgsLayoutPoint(x, y))
        legend.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": legend.uuid()}

    @command
    def add_layout_scalebar(
        self,
        layout_name,
        map_item_id=None,
        x=10,
        y=180,
        width=80,
        height=20,
        style="Single Box",
        **kwargs,
    ):
        """Add a scale bar to a print layout, linked to a map item."""
        from qgis.core import QgsLayoutItemScaleBar

        layout = self._get_layout(layout_name)
        bar = QgsLayoutItemScaleBar(layout)
        bar.setStyle(style)
        map_item = self._find_layout_map(layout, map_item_id)
        if map_item:
            bar.setLinkedMap(map_item)
        bar.applyDefaultSize()
        layout.addLayoutItem(bar)
        bar.attemptMove(QgsLayoutPoint(x, y))
        bar.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": bar.uuid()}

    @command
    def add_layout_picture(self, layout_name, path, x=10, y=10, width=30, height=30, **kwargs):
        """Add a picture/SVG (logo, north arrow) to a print layout."""
        from qgis.core import QgsLayoutItemPicture

        layout = self._get_layout(layout_name)
        pic = QgsLayoutItemPicture(layout)
        pic.setPicturePath(path)
        layout.addLayoutItem(pic)
        pic.attemptMove(QgsLayoutPoint(x, y))
        pic.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": pic.uuid()}

    @command
    def add_layout_table(
        self,
        layout_name,
        layer_id,
        x=10,
        y=10,
        width=180,
        height=80,
        max_rows=20,
        **kwargs,
    ):
        """Add an attribute table for a vector layer to a print layout."""
        from qgis.core import QgsLayoutFrame, QgsLayoutItemAttributeTable

        layer = self._get_vector_layer(layer_id)
        layout = self._get_layout(layout_name)
        table = QgsLayoutItemAttributeTable.create(layout)
        table.setVectorLayer(layer)
        table.setMaximumNumberOfFeatures(int(max_rows))
        layout.addMultiFrame(table)
        frame = QgsLayoutFrame(layout, table)
        frame.attemptMove(QgsLayoutPoint(x, y))
        frame.attemptResize(QgsLayoutSize(width, height))
        table.addFrame(frame)
        return {"ok": True, "uuid": frame.uuid()}

    @command
    def configure_atlas(
        self,
        layout_name,
        coverage_layer,
        enabled=True,
        page_name_expression=None,
        filter_expression=None,
        sort_expression=None,
        **kwargs,
    ):
        """Configure the atlas of a print layout (coverage layer, filter, sort)."""
        layer = self._get_vector_layer(coverage_layer)
        layout = self._get_layout(layout_name)
        atlas = layout.atlas()
        atlas.setEnabled(bool(enabled))
        atlas.setCoverageLayer(layer)
        if page_name_expression:
            atlas.setPageNameExpression(page_name_expression)
        # Set on every call: a reconfigure without a filter or sort used to
        # keep the previous call's, and count reflected it.
        atlas.setFilterFeatures(bool(filter_expression))
        atlas.setSortFeatures(bool(sort_expression))
        if filter_expression:
            # Returns (ok, error); a syntax error otherwise left count 0 and ok.
            ok, error = atlas.setFilterExpression(filter_expression)
            if not ok:
                raise CommandError(f"Atlas filter expression error: {error}")
        if sort_expression:
            atlas.setSortExpression(sort_expression)
        atlas.updateFeatures()
        return {
            "ok": True,
            "coverage_layer": layer.name(),
            "enabled": bool(enabled),
            "count": atlas.count(),
        }

    @command
    def export_atlas(self, layout_name, output_path, format="pdf", dpi=300, **kwargs):
        """Export an atlas: single multi-page PDF, or one image file per feature."""

        layout = self._get_layout(layout_name)
        atlas = layout.atlas()
        if not atlas.enabled():
            raise CommandError("Atlas not enabled; call configure_atlas first")
        atlas.updateFeatures()
        fmt = format.lower()
        if fmt == "pdf":
            settings = QgsLayoutExporter.PdfExportSettings()
            settings.dpi = dpi
            result, error = QgsLayoutExporter.exportToPdf(atlas, output_path, settings)
        elif fmt in ("png", "jpg", "jpeg", "tif", "tiff"):
            os.makedirs(output_path, exist_ok=True)
            settings = QgsLayoutExporter.ImageExportSettings()
            settings.dpi = dpi
            base = os.path.join(output_path, layout_name)
            result, error = QgsLayoutExporter.exportToImage(atlas, base, fmt, settings)
        else:
            raise CommandError(f"Unsupported atlas format: {format}")
        if result != LAYOUT_SUCCESS:
            raise CommandError(f"Atlas export failed: {error}")
        return {"ok": True, "output": output_path, "count": atlas.count()}

    @command
    def remove_layout(self, layout_name, **kwargs):
        """Remove a print layout from the project."""
        layout = self._get_layout(layout_name)
        QgsProject.instance().layoutManager().removeLayout(layout)
        return {"ok": True, "removed": layout_name}
