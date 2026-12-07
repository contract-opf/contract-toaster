/**
 * doneness.ts — how toasted the slice looks (issue #236).
 *
 * The toast plate (`artwork/toast.webp`) is photographed FULLY toasted, and the
 * designer's kit only ever dimmed or brightened that photograph a little with
 * the stage table's `filter`, so a slice looked toasted the moment a document
 * was uploaded. The owner asked for the opposite: white bread on upload,
 * progressively darker through each real pipeline stage, fully toasted when the
 * review is done. The plate is vendored read-only, so this is an override on our
 * side: a `filter` over the one plate, chosen here, painted through the
 * existing `--od-doneness` custom property.
 *
 * THE STAGES ARE THE ONES THE CONSOLE ALREADY KNOWS. Nothing here invents a
 * phase: the four `progress_stage` tokens in `state.ts`'s `stages` table, the
 * uploaded/queued state before them, and DONE after them. A document that has
 * only been chosen (and is being preflighted, which is a check on the file, not
 * a stage of the review) or queued has not started, so it is level 0.
 *
 *   0  untoasted   EMPTY / LOADED / SUBMITTING / PENDING / CANCELLED, and a
 *                  RUNNING review that has not reported a stage yet
 *   1  primary_pass      2  critic_pass      3  reconciliation      4  redline
 *   5  toasted     DONE and the two manual-review states (the pipeline ran to
 *                  the end)
 *
 * ERROR is not a level. It keeps the burnt treatment (`BURNT_FILTER`) exactly as
 * before.
 *
 * NO ANIMATION. Each change of level is a step in a static `filter`: nothing
 * here transitions, so `prefers-reduced-motion` needs no override.
 */
import { stageInfo } from "./state";
import type { ReviewModel } from "./types";

/** The last level: fully toasted. `0` is untoasted white. */
export const MAX_DONENESS = 5;

/** The existing burnt treatment, unchanged from the supplier's kit. */
export const BURNT_FILTER = "brightness(.23) saturate(.25)";

type Progress = Pick<ReviewModel, "status" | "stage">;

/** Where a review is in the toasting: `0` (white) to `MAX_DONENESS`. */
export function donenessLevel(m: Progress): number {
  switch (m.status) {
    case "DONE":
    case "MANUAL_REVIEW_REQUIRED":
    case "ERROR_MANUAL_REVIEW_REQUIRED":
      return MAX_DONENESS;
    case "RUNNING":
    case "PENDING":
      // `stageInfo` refuses a token it does not know, which beats inventing a
      // step; a stage's own number is its level.
      return stageInfo(m.stage)?.step ?? 0;
    default:
      return 0;
  }
}

/**
 * How dark a level is, `0` (white bread) to `1` (the plate as photographed).
 * Strictly increasing in the level, which the test pins.
 */
export const donenessDarkness = (level: number): number =>
  Math.min(Math.max(level, 0), MAX_DONENESS) / MAX_DONENESS;

/**
 * The `filter` that paints a level over the toasted plate.
 *
 * Lighter levels desaturate the golden-brown and push it toward white:
 * `saturate` falls and `brightness` rises as the darkness falls. Level 5 is the
 * plate as it always rendered (`brightness(.97)`).
 */
export function donenessFilter(level: number): string {
  const d = donenessDarkness(level);
  const saturate = 0.12 + 0.88 * d;
  const brightness = 0.97 + 1.1 * (1 - d) ** 1.4;
  return `saturate(${saturate.toFixed(3)}) brightness(${brightness.toFixed(3)})`;
}

/** The `--od-doneness` value for a model: burnt on ERROR, else its level. */
export function donenessStyleValue(m: Progress): string {
  return m.status === "ERROR" ? BURNT_FILTER : donenessFilter(donenessLevel(m));
}
