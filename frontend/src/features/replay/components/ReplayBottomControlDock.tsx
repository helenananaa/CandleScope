import React from "react";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import ReplayControlBar, { type ReplayPlayback } from "./ReplayControlBar.js";
import type { ReplayRuntime } from "../useReplayRuntime.js";
import type { ReplayViewerRuntime } from "../useReplayViewerRuntime.js";


export interface ReplayBottomControlDockProps {
  readonly playbackRef?: React.Ref<ReplayPlayback> | undefined;
  readonly runtime: ReplayRuntime;
  readonly viewer: ReplayViewerRuntime;
  readonly publicTimeLabel?: string | undefined;
  readonly independentCharts?: boolean;
}

function ReplayBottomControlDock({ runtime, viewer, playbackRef, publicTimeLabel, independentCharts }: ReplayBottomControlDockProps) {
  useLocale();
  return (
    <div
      className="replay-bottom-control-dock"
      data-replay-control-location="bottom"
      aria-label={t("replay.control.dock")}
    >
      <ReplayControlBar playbackRef={playbackRef} runtime={runtime} viewer={viewer} publicTimeLabel={publicTimeLabel} independentCharts={independentCharts ?? false} />
    </div>
  );
}

export default React.memo(ReplayBottomControlDock);
