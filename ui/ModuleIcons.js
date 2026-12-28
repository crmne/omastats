.pragma library

// Hand-drawn bar icon set, as SVG path data on a shared 24x24 grid.
//
// The bar's other icons are clean silhouettes with roughly one-device-pixel
// strokes. Nerd Font glyphs for CPU and memory carry detail that turns to
// mush at bar size, so the module icons are drawn here instead: one stroke
// weight, one live area, one optical height.
//
// Conventions:
//   * live area is 2..22 on both axes
//   * subpaths wind clockwise; holes wind counter-clockwise and are filled
//     with WindingFill, so overlapping parts union instead of cancelling
//     each other out

function rr(x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2)
  return "M" + (x + r) + " " + y +
    " H" + (x + w - r) + " A" + r + " " + r + " 0 0 1 " + (x + w) + " " + (y + r) +
    " V" + (y + h - r) + " A" + r + " " + r + " 0 0 1 " + (x + w - r) + " " + (y + h) +
    " H" + (x + r) + " A" + r + " " + r + " 0 0 1 " + x + " " + (y + h - r) +
    " V" + (y + r) + " A" + r + " " + r + " 0 0 1 " + (x + r) + " " + y + " Z"
}

function rrHole(x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2)
  return "M" + (x + r) + " " + y +
    " A" + r + " " + r + " 0 0 0 " + x + " " + (y + r) +
    " V" + (y + h - r) + " A" + r + " " + r + " 0 0 0 " + (x + r) + " " + (y + h) +
    " H" + (x + w - r) + " A" + r + " " + r + " 0 0 0 " + (x + w) + " " + (y + h - r) +
    " V" + (y + r) + " A" + r + " " + r + " 0 0 0 " + (x + w - r) + " " + y + " Z"
}

function circ(cx, cy, r) {
  return "M" + (cx - r) + " " + cy +
    " A" + r + " " + r + " 0 1 1 " + (cx + r) + " " + cy +
    " A" + r + " " + r + " 0 1 1 " + (cx - r) + " " + cy + " Z"
}

function circHole(cx, cy, r) {
  return "M" + (cx - r) + " " + cy +
    " A" + r + " " + r + " 0 1 0 " + (cx + r) + " " + cy +
    " A" + r + " " + r + " 0 1 0 " + (cx - r) + " " + cy + " Z"
}

function polygon(points) {
  var out = "M" + points[0][0] + " " + points[0][1]
  for (var i = 1; i < points.length; i++) out += " L" + points[i][0] + " " + points[i][1]
  return out + " Z"
}

function blade(degrees) {
  var skew = 22
  var ang = (degrees + skew) * Math.PI / 180
  var dist = 5.8
  var r = 3.5
  var cx = 12 + dist * Math.cos(ang)
  var cy = 12 + dist * Math.sin(ang)
  var px = -Math.sin(ang) * r
  var py = Math.cos(ang) * r
  return "M12 12 L" + (cx - px) + " " + (cy - py) +
    " A" + r + " " + r + " 0 1 1 " + (cx + px) + " " + (cy + py) + " Z"
}

// Painted height of each drawing. The renderer scales every icon so these
// land on the same optical height instead of sharing only the viewBox.
var ART_HEIGHT = {
  cpu: 20,
  gpu: 19,
  memory: 17.5,
  disk: 20,
  network: 15,
  temperature: 20,
  fan: 20,
  battery: 15,
  power: 20
}

function artHeight(stat) {
  var h = ART_HEIGHT[String(stat || "")]
  return h === undefined ? 20 : h
}

function pathFor(stat) {
  switch (String(stat || "")) {
    // Processor: pins, a square package outline, and a solid die.
    case "cpu":
      return [
        rr(8.3, 2, 2.4, 3.6, 1), rr(13.3, 2, 2.4, 3.6, 1),
        rr(8.3, 18.4, 2.4, 3.6, 1), rr(13.3, 18.4, 2.4, 3.6, 1),
        rr(2, 8.3, 3.6, 2.4, 1), rr(2, 13.3, 3.6, 2.4, 1),
        rr(18.4, 8.3, 3.6, 2.4, 1), rr(18.4, 13.3, 3.6, 2.4, 1),
        rr(5.5, 5.5, 13, 13, 2.4), rrHole(7.7, 7.7, 8.6, 8.6, 1.3),
        rr(10, 10, 4, 4, 1)
      ].join(" ")

    // Memory module: board outline, bottom keying notch, and contacts.
    case "memory":
      return [
        rr(2, 3.5, 20, 12.5, 2.2), rrHole(4.2, 5.7, 15.6, 6.7, 1.2),
        rrHole(10.9, 12.8, 2.2, 3.2, 0.4),
        rr(4.4, 16, 2.6, 5, 0.8), rr(9.1, 16, 2.6, 5, 0.8),
        rr(13.8, 16, 2.6, 5, 0.8), rr(18.5, 16, 2.6, 5, 0.8)
      ].join(" ")

    // Graphics card seen face-on: one large fan, vent slots, and a split
    // PCIe edge connector.
    case "gpu":
      return [
        rr(2.5, 4, 19, 13.5, 2.2), rrHole(4.6, 6.1, 14.8, 9.3, 1.4),
        circ(10.3, 10.75, 3.1), circHole(10.3, 10.75, 1.05),
        rr(15.2, 8.5, 4, 1.6, 0.8), rr(15.2, 11.5, 4, 1.6, 0.8),
        rr(5, 18.2, 3.2, 3.5, 0.7), rr(9.5, 18.2, 8.5, 3.5, 0.7)
      ].join(" ")

    // Drive: body outline, platter ring, and activity light.
    case "disk":
      return [
        rr(4, 2, 16, 20, 2.4), rrHole(6, 4, 12, 16, 1.4),
        circ(11.7, 10.3, 4), circHole(11.7, 10.3, 2.1),
        circ(15.7, 17, 1.05)
      ].join(" ")

    // Network throughput: two arrows pointing in opposite directions.
    case "network":
      return [
        rr(3, 6.9, 12.4, 2.5, 1.25),
        polygon([[14, 4.5], [21, 8.15], [14, 11.8]]),
        rr(8.6, 14.6, 12.4, 2.5, 1.25),
        polygon([[10, 12.2], [3, 15.85], [10, 19.5]])
      ].join(" ")

    // Thermometer: solid stem running into a bulb.
    case "temperature":
      return [
        rr(9.2, 2, 5.6, 13, 2.8),
        circ(12, 17, 5)
      ].join(" ")

    // Fan: four skewed blades around a hub.
    case "fan":
      return [
        blade(-90), blade(0), blade(90), blade(180),
        circ(12, 12, 2.3)
      ].join(" ")

    // Battery: body outline, terminal, and an inner charge well whose fill
    // ModuleIcon.qml draws from the current level.
    case "battery":
      return [
        rr(4, 4.5, 15, 15, 2.4), rrHole(5.8, 6.3, 11.4, 11.4, 1.4),
        rr(19.5, 9, 2.5, 6, 1)
      ].join(" ")

    // Power: a lightning bolt.
    case "power":
      return polygon([[13.4, 2], [5, 13], [10.6, 13], [9, 22], [19, 10.5], [13, 10.5], [15.2, 2]])
  }
  return ""
}
