/**
 * Interactive Leaflet map for Sofia Transfer Pulse (Bulgarian).
 * Renders real Sofia Metro M1–M4 polylines, 55 transfer hubs, and 36 shared corridors.
 */

import { bgRouteLabel, fmtMinBg, formatBgPlace, waitStatusColor } from "./i18n.js";

export class SofiaPulseMap {
  constructor(containerId, callbacks) {
    this.callbacks = callbacks;
    this.map = L.map(containerId, {
      center: [42.6945, 23.3219],
      zoom: 12,
      zoomControl: true,
      scrollWheelZoom: true,
    });

    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }).addTo(this.map);

    const el = document.getElementById(containerId);
    if (el && typeof ResizeObserver !== "undefined") {
      new ResizeObserver(() => this.map.invalidateSize()).observe(el);
    }
    setTimeout(() => this.map.invalidateSize(), 200);

    this.metroLayer = L.layerGroup().addTo(this.map);
    this.corridorLayer = L.layerGroup().addTo(this.map);
    this.hubLayer = L.layerGroup().addTo(this.map);

    this.hubMarkers = new Map();
    this.corridorMarkers = new Map();
  }

  renderMetroLines(geojson) {
    this.metroLayer.clearLayers();
    if (!geojson || !geojson.features) return;
    L.geoJSON(geojson, {
      style: (feature) => ({
        color: feature.properties.color || "#1F64B4",
        weight: 3.5,
        opacity: 0.72,
      }),
      onEachFeature: (feature, layer) => {
        const lineName = bgRouteLabel(`Metro ${feature.properties.name}`);
        layer.bindTooltip(lineName, {
          className: "sofia-tooltip",
          sticky: true,
        });
      },
    }).addTo(this.metroLayer);
  }

  renderEntities({ hubs, corridors, scenario, layerMode, selectedHubId, selectedCorridorId }) {
    this.hubLayer.clearLayers();
    this.corridorLayer.clearLayers();
    this.hubMarkers.clear();
    this.corridorMarkers.clear();

    const showHubs = layerMode === "both" || layerMode === "hubs";
    const showCorridors = layerMode === "both" || layerMode === "corridors";

    if (showCorridors) {
      corridors.forEach((c) => {
        const isSelected = c.corridor_id === selectedCorridorId;
        const ewt = scenario === "optimized" ? c.optimized_stoch_ewt_s : c.baseline_stoch_ewt_s;
        const color = ewt < 30 ? "#16794B" : ewt <= 45 ? "#B97810" : "#C0362C";
        const size = isSelected ? 15 : 11;
        const border = isSelected ? "2.5px solid #15181C" : "1.5px solid #FFFFFF";

        const icon = L.divIcon({
          className: "",
          html: `<div style="width:${size}px;height:${size}px;background:${color};transform:rotate(45deg);border:${border};box-shadow:0 1px 4px rgba(0,0,0,0.32);"></div>`,
          iconSize: [size, size],
          iconAnchor: [size / 2, size / 2],
        });

        const name = formatBgPlace(c.corridor_name_bg || c.corridor_name_en);
        const marker = L.marker([c.anchor_lat, c.anchor_lon], { icon, zIndexOffset: isSelected ? 400 : 100 });
        marker.bindTooltip(
          `<strong>${name}</strong><br>${c.route_labels.length} линии · излишно чакане ${c.baseline_sched_ewt_s.toFixed(0)} → ${c.optimized_sched_ewt_s.toFixed(0)} сек (-${c.ewt_saved_pct.toFixed(0)}%)`,
          { className: "sofia-tooltip", direction: "top", offset: [0, -6] }
        );
        marker.on("click", () => this.callbacks.onSelectCorridor(c.corridor_id));
        marker.addTo(this.corridorLayer);
        this.corridorMarkers.set(c.corridor_id, marker);
      });
    }

    if (showHubs) {
      hubs.forEach((h) => {
        const waitSec = scenario === "optimized" ? h.display_opt_wait_s : h.display_base_wait_s;
        const fillColor = waitStatusColor(waitSec);
        const isSelected = h.hub_id === selectedHubId;
        const radius = Math.min(13, 6 + Math.sqrt(h.display_pair_count || 1) * 1.9) + (isSelected ? 2.5 : 0);

        const marker = L.circleMarker([h.lat, h.lon], {
          radius,
          fillColor,
          color: isSelected ? "#15181C" : "#FFFFFF",
          weight: isSelected ? 3 : 1.75,
          opacity: 1,
          fillOpacity: 0.92,
        });

        const name = formatBgPlace(h.name_bg || h.name_en);
        const metroBadge =
          h.metro_lines && h.metro_lines.length
            ? ` (${h.metro_lines.map((m) => m.replace(/^M/, "М")).join("/")})`
            : "";
        const tip = `<strong>${name}${metroBadge}</strong><br>Средно чакане: ${fmtMinBg(h.display_base_wait_s)} → ${fmtMinBg(h.display_opt_wait_s)}`;
        marker.bindTooltip(tip, { className: "sofia-tooltip", direction: "top", offset: [0, -radius] });
        marker.on("click", () => this.callbacks.onSelectHub(h.hub_id));
        marker.addTo(this.hubLayer);
        if (isSelected) marker.bringToFront();
        this.hubMarkers.set(h.hub_id, marker);
      });
    }
  }

  focusPoint(lat, lon, zoom = 14) {
    this.map.flyTo([lat, lon], Math.max(this.map.getZoom(), zoom), { duration: 0.55 });
  }
}
