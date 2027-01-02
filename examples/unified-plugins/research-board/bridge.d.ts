/** Global API in a signed, isolated workspace document only. */
type CandleViewRow = Readonly<Record<string, string | number | boolean | null>>;
interface CandleViewFrame {
  readonly revision: number;
  select(row: number): void;
  notice(row: number): void;
}
declare const CandleView: {
  /** Subscribe to new snapshots. The disposer only removes this listener. */
  subscribe(render: (rows: readonly CandleViewRow[], frame: CandleViewFrame) => void): () => void;
  /** Ask for an integer CSS height in the signed host range, 120 through 540. */
  height(height: number): void;
};
