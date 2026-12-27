import { STUDIES } from "./studyCatalog.js";
import { calculateStudy, studyInputs, type StudyBar } from "./studyCalculation.js";

export interface StudyTask {
  id: string;
  code: string;
  params: Record<string, unknown>;
}
export interface StudyBatch {
  rows: StudyBar[];
  interval: number;
  tasks: StudyTask[];
}
export interface StudyResult {
  id: string;
  plots: Float64Array[];
  error?: string;
}
export function runStudies({ rows, interval, tasks }: StudyBatch): StudyResult[] {
  const inputs = studyInputs(rows);
  return tasks.map((task) => {
    const spec = STUDIES.find((s) => s.code === task.code);
    try {
      if (!spec) throw new Error("Unknown chart study");
      return { id: task.id, plots: calculateStudy(spec, task.params, inputs, interval) };
    } catch (err) {
      return { id: task.id, plots: [], error: err instanceof Error ? err.message : "Study failed" };
    }
  });
}
if (typeof self !== "undefined" && typeof document === "undefined") {
  self.onmessage = (event: MessageEvent<StudyBatch>) => {
    const results = runStudies(event.data);
    self.postMessage(results, { transfer: results.flatMap((item) => item.plots.map((v) => v.buffer)) });
  };
}
