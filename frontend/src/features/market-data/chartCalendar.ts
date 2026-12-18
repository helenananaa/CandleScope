import { createContext } from "react";

/** Chart positions and linked navigation stay on the source timeline.
 * Only the dialog input and messages use the disclosed calendar. */
export function chartCalendar(offsetMs = 0) {
  return {
    toChart: (calendarMs: number) => calendarMs - offsetMs,
    toCalendar: (chartMs: number) => chartMs + offsetMs,
  };
}

export const ChartCalendarContext = createContext(chartCalendar());
