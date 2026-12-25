.pragma library

// Omarchy hands a plugin's service only to widgets on its built-in bar. On a
// replacement or cloned bar, bar.shell.serviceFor() always answers null, so
// OmaStatsService publishes itself here and OmaStatsWidget reads it. Both sit
// in the same directory and share this one copy.
var active = null

function publish(service) { active = service }
function current() { return active }
// A service that is going away must not clear one that has taken its place.
function clear(service) { if (active === service) active = null }
