// Loads the real service and widget the way Omarchy does and reports what
// each widget finds. Run through scripts/test-widget-service.py.
import QtQuick
import Quickshell
import qs.Ui
import qs.services
import "plugin" as Plugin
import "plugin/Model.js" as Model

ShellRoot {
  id: shell

  property var service: null
  property var decoy: null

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
  TestBar { id: builtInBar; shell: hosted }

  Component { id: serviceComponent; Plugin.OmaStatsService {} }
  // Just enough of a service to be told apart from the real one.
  Component {
    id: decoyComponent
    QtObject {
      property var snapshot: ({})
      property var history: Model.emptyHistory()
      property bool ready: false
      property var savedBarConfig: null
      function registerSettings(key, settings) {}
      function unregisterSettings(key) {}
      function registerInstance(item) {}
      function unregisterInstance(item) {}
    }
  }

  FloatingWindow {
    implicitWidth: 800
    implicitHeight: 100
    Row {
      height: 26
      Plugin.OmaStatsWidget { id: widget; bar: replacementBar }
      Plugin.OmaStatsWidget { id: second; bar: secondBar }
      Loader {
        id: builtIn
        active: false
        sourceComponent: Plugin.OmaStatsWidget { bar: builtInBar }
      }
    }
  }

  // Each step runs its check once it holds, or fails after eight seconds.
  property int step: 0
  property int waited: 0
  readonly property var steps: [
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
