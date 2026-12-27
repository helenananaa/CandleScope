import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { commonTimeZones, compactZoneOffset, displayTimeZoneLabel, otherTimeZones, resolveDisplayTimeZone } from "../../features/settings/displayTimeZones.js";
import { localTimeZone } from "../../utils/zonedDateTimeInput.js";
import { normalizeSettings } from "../../features/settings/chartAppearanceSettings.js";
import { t } from "../../i18n/index.js";
import HeaderActions from "../HeaderActions.js";
import MarketClock from "../MarketClock.js";

test("the status clock uses real offsets at DST boundaries and preserves fractional hours", () => {
  const spring = Date.UTC(2026, 2, 8, 7);
  assert.equal(compactZoneOffset(spring - 1, "America/New_York"), "UTC−5");
  assert.equal(compactZoneOffset(spring, "America/New_York"), "UTC−4");
  assert.equal(compactZoneOffset(spring, "UTC"), "UTC");
  assert.equal(compactZoneOffset(spring, "Asia/Shanghai"), "UTC+8");
  assert.equal(compactZoneOffset(spring, "Asia/Kathmandu"), "UTC+5:45");
  assert.equal(compactZoneOffset(spring, "America/St_Johns"), "UTC−2:30");
});

test("the settings and clock lists keep one entry per zone and fall back to the device", () => {
  assert.equal(resolveDisplayTimeZone("Local"), localTimeZone());
  assert.equal(resolveDisplayTimeZone("unknown/zone"), localTimeZone());
  assert.equal(normalizeSettings({ timezone: "bad/zone" }).timezone, "Local");
  assert.equal(normalizeSettings({ timezone: "Asia/Tokyo" }).timezone, "Asia/Tokyo");
  assert.equal(resolveDisplayTimeZone("UTC"), "UTC");
  const choices = ["Local", ...commonTimeZones, ...otherTimeZones()];
  assert.equal(new Set(choices).size, choices.length);
  assert.ok(Intl.supportedValuesOf("timeZone").every(zone => choices.includes(zone)));
  assert.equal(displayTimeZoneLabel("Asia/Shanghai"), t("settings.appearance.timezoneShanghai"));
  assert.equal(displayTimeZoneLabel("America/Argentina/Buenos_Aires"), "America/Argentina/Buenos Aires");
});

test("market clock has a fixed 24-hour readout and names the display zone", () => {
  const html = renderToStaticMarkup(<MarketClock timezone="Asia/Shanghai" onChange={() => {}} />);
  assert.match(html, /<time>\d{2}:\d{2}:\d{2}<\/time>/);
  assert.match(html, /UTC\+8/);
  assert.match(html, /aria-label="[^"]*Asia\/Shanghai"/);
  assert.match(html, /aria-haspopup="dialog"/);
  const local = renderToStaticMarkup(<MarketClock timezone="Local" onChange={() => {}} />);
  assert.ok(local.includes(displayTimeZoneLabel("Local")));
  assert.doesNotMatch(local, /Etc\/GMT/);
});

test("a header calendar action preserves its label and shortcut in an icon button", () => {
  const html = renderToStaticMarkup(<HeaderActions actions={[{
    id: "chart-time", icon: "calendar-arrow", label: "Go to date", title: "Go to date (Alt+G)",
    hasPopup: "dialog", onSelect() {},
  }]} />);
  assert.match(html, /aria-label="Go to date"/);
  assert.match(html, /title="Go to date \(Alt\+G\)"/);
  assert.match(html, /aria-haspopup="dialog"/);
  assert.doesNotMatch(html, />Go to date</);
});
