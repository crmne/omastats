// Loads the real service and widget the way Omarchy does and reports what
// each widget finds. Run through scripts/test-widget-service.py.
import QtQuick
import Quickshell
import qs.Ui
import qs.services
import "plugin" as Plugin
import "plugin/ui" as PluginUi
import "plugin/Model.js" as Model

ShellRoot {
  id: shell

  property var service: null
  property var decoy: null
  property int sampleTime: 0

  function findItem(parent, matches) {
    if (matches(parent)) return parent
    for (var child of parent.children) {
      var found = findItem(child, matches)
      if (found) return found
    }
    return null
  }

  function sample() {
    shell.decoy.snapshot = {
      t: ++shell.sampleTime, interval: 1, cpu: { total: 98 },
      battery: { present: true, percent: 10 },
      disks: { read: 1048576, write: 2048, perDisk: { sda: { id: "ata-original" }, sdb: {} },
        volumes: [{ disk: "sda", mount: "/", used: 42, size: 100 }] }
    }
  }

  function check(name, ok) { console.log("OMASTATS-TEST " + JSON.stringify({ name: name, ok: !!ok })) }

  // What pluginShellForBarEntry() in Omarchy's shell.qml gives a widget on a
  // replacement or cloned bar: a facade with no service lookup at all.
  PluginShellApi { id: serviceless; pluginId: "crmne.omastats" }
  PluginShellApi {
    id: hosted
    pluginId: "crmne.omastats"
    _serviceLookup: function(id) { return id === "crmne.omastats" ? shell.decoy : null }
  }

  component TestBar: PluginBarApi {
    pluginId: "crmne.omastats"
    moduleName: "crmne.omastats"
    barSize: 26
  }
  TestBar { id: replacementBar; shell: serviceless }
  TestBar { id: secondBar; shell: serviceless }
  TestBar { id: builtInBar; shell: hosted; vertical: true }

  Component { id: serviceComponent; Plugin.OmaStatsService {} }
  // Just enough of a service to be told apart from the real one.
  Component {
    id: decoyComponent
    QtObject {
      property var snapshot: ({})
      property var history: Model.emptyHistory()
      property bool ready: false
      property var savedBarConfig: null
      property color series1: "white"
      property color series2: "gray"
      property color warn: "orange"
      property color danger: "red"
      function acquireDetail() {}
      function releaseDetail() {}
      function setFocus(tab) {}
      function registerSettings(key, settings) {}
      function unregisterSettings(key) {}
      function registerInstance(item) {}
      function unregisterInstance(item) {}
    }
  }

  FloatingWindow {
    implicitWidth: 800
    implicitHeight: 340
    Row {
      height: 26
      Plugin.OmaStatsWidget { id: widget; bar: replacementBar }
      Plugin.OmaStatsWidget { id: second; bar: secondBar }
      PluginUi.BarReadout {
        id: horizontalBattery
        bar: replacementBar
        service: shell.decoy
        module: "battery"
        mode: "text"
        labelMode: "icon"
      }
      PluginUi.BarReadout {
        id: verticalBattery
        bar: builtInBar
        service: shell.decoy
        module: "battery"
        mode: "text"
        labelMode: "icon"
      }
      Loader {
        id: builtIn
        active: false
        sourceComponent: Plugin.OmaStatsWidget {
          bar: builtInBar
          settings: ({ highlightUsage: true, barDisks: "all:both" })
        }
      }
    }
  }

  // Each step runs its check once it holds, or fails after eight seconds.
  property int step: 0
  property int waited: 0
  readonly property var steps: [
    { name: "closing a disk panel without a service clears the target",
      ok: function() {
        widget.onBarButton("disks", Qt.LeftButton, "sda")
        var opened = widget.opened && widget.requestedDisk === "sda"
        widget.close()
        return opened && widget.requestedDisk === ""
      }, then: function() {} },
    { name: "a replacement bar's serviceFor finds nothing",
      ok: function() { return serviceless.serviceFor("crmne.omastats") === null && widget.service === null },
      then: function() { shell.service = serviceComponent.createObject(null) } },
    { name: "a widget on a replacement bar finds the service that loads after it",
      ok: function() { return !!shell.service && widget.service === shell.service },
      then: function() {} },
    { name: "every widget shares that service",
      ok: function() { return second.service === shell.service && shell.service.instances.length === 2 },
      then: function() {} },
    { name: "live readings reach the widget",
      ok: function() { return !!widget.service && widget.service.ready && widget.service.snapshot.cpu.total !== undefined },
      then: function() { console.log("OMASTATS-SAMPLERS") } },
    { name: "one sampler serves both widgets", pause: 1500, ok: function() { return true },
      then: function() { shell.service.destroy() } },
    { name: "the widget lets go of a service that was unloaded",
      ok: function() { return widget.service === null && second.service === null },
      then: function() { shell.service = serviceComponent.createObject(null) } },
    { name: "the widget finds the service again after a plugin reload",
      ok: function() { return !!shell.service && widget.service === shell.service && second.service === shell.service },
      then: function() { shell.decoy = decoyComponent.createObject(null); builtIn.active = true } },
    { name: "the built-in bar's own lookup comes first",
      ok: function() { return !!builtIn.item && builtIn.item.service === shell.decoy },
      then: function() { shell.decoy.ready = true; shell.sample() } },
    { name: "Standard view keeps its readouts long enough to show critical usage",
      ok: function() {
        var cpu = shell.findItem(builtIn.item, item => item.module === "cpu")
        if (cpu && cpu.pillSeverity === 2) return true
        if (shell.waited % 1000 === 0) shell.sample()
        return false
      },
      then: function() {} },
    { name: "vertical disk pills include capacity and both rates in Both mode",
      ok: function() {
        var disk = shell.findItem(builtIn.item, item => item.module === "disks")
        if (!disk) return false
        var pill = shell.findItem(disk, item => item.vertical && item.verticalSecondary !== undefined)
        if (!pill || pill.verticalText !== "42%") return false
        var rates = shell.findItem(pill, item => item.text === "1.0M\n2K" && item.lineCount === 2)
        return rates && rates.visible
      },
      then: function() { builtIn.item.onBarButton("disks", Qt.LeftButton, "ata-original") } },
    { name: "clicking the previous disk target selects it again after a manual selection",
      ok: function() {
        var page = shell.findItem(builtIn.item, item => item.picked !== undefined)
        if (!page || page.selected !== "sda") return false
        page.select("sdb")
        if (page.selected !== "sdb") return false
        builtIn.item.onBarButton("disks", Qt.LeftButton, "ata-original")
        return builtIn.item.opened && page.selected === "sda"
      },
      then: function() {} },
    { name: "clicking the displayed disk closes the panel",
      ok: function() {
        builtIn.item.onBarButton("disks", Qt.LeftButton, "ata-original")
        return !builtIn.item.opened
      },
      then: function() { builtIn.item.onBarButton("disks", Qt.LeftButton, "ata-original") } },
    { name: "unplugging a highlighted drive returns to All disks",
      ok: function() {
        var page = shell.findItem(builtIn.item, item => item.picked !== undefined)
        if (!page || page.selected !== "sda") return false
        shell.decoy.snapshot = { disks: { read: 12345, perDisk: { sdb: {} } } }
        return page.selected === "all" && page.readRate === 12345 && builtIn.item.requestedDisk === ""
      },
      then: function() {
        // A different drive can inherit the old kernel name.
        shell.decoy.snapshot = { battery: { present: true, percent: 10 },
          disks: { perDisk: { sda: { id: "ata-replacement" } } } }
      } },
    { name: "the replacement drive stays unselected",
      ok: function() {
        var page = shell.findItem(builtIn.item, item => item.picked !== undefined)
        return page && page.selected === "all"
      },
      then: function() {
        shell.decoy.snapshot = { t: ++shell.sampleTime, interval: 1,
          battery: { present: true, percent: 10 },
          disks: { read: 100, write: 100,
            perDisk: { sda: { id: "ata-replacement", idStable: true, diskseq: 10 },
                       sdb: { id: "ata-second", idStable: true, diskseq: 11 } },
            volumes: [{ disk: "sdb", key: "sdb", mount: "/data", used: 10, size: 100 }] } }
      } },
    { name: "a manual disk choice survives while its volume is present",
      ok: function() {
        var page = shell.findItem(builtIn.item, item => item.picked !== undefined)
        if (!page || !builtIn.item.opened) return false
        page.select("sdb")
        return page.selected === "sdb" && page.picked === "sdb" && page.pickedIdentity === "id:ata-second"
      },
      then: function() {
        shell.decoy.snapshot = { t: ++shell.sampleTime, interval: 1,
          battery: { present: true, percent: 10 },
          disks: { read: 100, write: 100,
            perDisk: { sda: { id: "ata-replacement", idStable: true, diskseq: 10 },
                       sdb: { id: "ata-second-new", idStable: true, diskseq: 12 } },
            volumes: [{ disk: "sdb", key: "sdb", mount: "/data", used: 10, size: 100 }] } }
      } },
    { name: "a replacement drive does not inherit a manual disk choice",
      ok: function() {
        var page = shell.findItem(builtIn.item, item => item.picked !== undefined)
        return page && page.picked === "" && page.selected === "all"
      },
      then: function() {
        builtIn.item.close()
        builtIn.item.settings = { modules: "sensors" }
        builtIn.item.showTab("settings")
        builtIn.item.open()
      } },
    { name: "Sensors shows the Look control with Pill and Figure options",
      ok: function() {
        var row = shell.findItem(builtIn.item, item => item.moduleId === "sensors")
        if (!row) return false
        var look = shell.findItem(row, item => item.label === "Look")
        return look && look.visible && look.options.map(option => option.label).join(",") === "Pill,Figure"
      },
      then: function() {} },
    { name: "battery Figure icons show 10 percent on both bar orientations",
      ok: function() {
        function chargeIcon(item) { return item.visible && item.stat === "battery" }
        var horizontal = shell.findItem(horizontalBattery, chargeIcon)
        var vertical = shell.findItem(verticalBattery, chargeIcon)
        return horizontal && vertical && horizontal.level === 0.1 && vertical.level === 0.1
      },
      then: function() {} }
  ]

  Timer {
    interval: 100
    repeat: true
    running: true
    onTriggered: {
      var current = shell.steps[shell.step]
      shell.waited += interval
      if (current.pause && shell.waited < current.pause) return
      var ok = current.ok()
      if (!ok && shell.waited < 8000) return
      shell.check(current.name, ok)
      if (ok) current.then()
      shell.waited = 0
      shell.step += 1
      if (!ok || shell.step >= shell.steps.length) {
        console.log("OMASTATS-DONE")
        running = false
        Qt.quit()
      }
    }
  }
}
