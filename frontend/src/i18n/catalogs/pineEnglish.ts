export const pineEnglish = {
  "pine.host.alerts": "Send confirmed Pine alerts to the notification center",
  "pine.host.alertHint": "Requires an active chart subscription. History and previews never notify. Manage the created Pine rule's channels and pause state in Alerts.",
  "pine.host.alertsUnavailable": "Not available on this chart: it has no live indicator subscription, so Pine alerts cannot arm.",
  "pine.host.recovered": "Pine state restored from recorded updates. Ticks missed while disconnected can't be recovered.",
  "pine.host.resetNotice": "Pine state restarted because its inputs or history changed; prior intrabar state was cleared.",
  "pine.host.runtimeResetNotice": "The Pine runtime restarted from confirmed history. Prior intrabar state was cleared.",
  "pine.host.alertFailed": "Pine notification delivery failed. Check the alert service.",
  "pine.host.title": "Pine market inputs",
  "pine.host.json": "Run inputs (JSON)",
  "pine.host.hint": "Exchange price and quantity precision are filled in when available. Override chartMetadata, symbolMetadata, currencyRates, barCalendars, sessionWindows or executionTimes here; indicators also accept libraries and contexts. Saved inputs are used to confirm each run uses the same inputs.",
  "pine.host.reset": "Restart Pine state on next run",
  "pine.host.resetHint": "A restart discards intrabar state. Recovery replays observed updates; it cannot reconstruct ticks missed while disconnected.",
};
