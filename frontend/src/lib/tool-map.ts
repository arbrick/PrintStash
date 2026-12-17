/** Logical filament to physical toolhead mapping for four-tool printers (Snapmaker U1). */
import type { ArtifactRequirement, MaterialSlotRead } from "@/types";

export const TOOL_COUNT = 4;
const NO_COLOR_DISTANCE = 195075;

export interface JobFilament {
  type: string | null;
  color: string | null;
}

export type ToolSlot = Pick<MaterialSlotRead, "state" | "material_type" | "color_hex">;

/** One entry per logical filament index; gaps stay unknown so positions line up. */
export function jobFilaments(requirements: readonly ArtifactRequirement[]): JobFilament[] {
  const count = requirements.reduce((max, item) => Math.max(max, item.tool_index + 1), 0);
  return Array.from({ length: count }, (_, index) => {
    const found = requirements.find((item) => item.tool_index === index);
    return { type: found?.material_type ?? null, color: found?.color_hex ?? null };
  });
}

/** The four toolheads in order; a tool the printer has not reported counts as empty. */
export function toolSlots(slots: readonly MaterialSlotRead[]): ToolSlot[] {
  return Array.from(
    { length: TOOL_COUNT },
    (_, tool) =>
      slots.find((slot) => slot.slot_key === `tool${tool}`) ?? {
        state: "empty",
        material_type: null,
        color_hex: null,
      },
  );
}

function channels(color: string | null): number[] | null {
  const match = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})/i.exec(color ?? "");
  return match ? match.slice(1).map((part) => Number.parseInt(part, 16)) : null;
}

function score(filament: JobFilament, slot: ToolSlot): number {
  const wanted = channels(filament.color);
  const loaded = channels(slot.color_hex);
  const distance =
    wanted && loaded
      ? wanted.reduce((sum, value, index) => sum + (value - loaded[index]) ** 2, 0)
      : NO_COLOR_DISTANCE;
  if (slot.state !== "loaded") return 2e6 + distance;
  const type = filament.type?.trim().toLowerCase();
  const sameType = !!type && type === slot.material_type?.trim().toLowerCase();
  return sameType ? distance : 1e6 + distance;
}

/** Greedy lowest score first; ties go to the lower filament, then the lower tool. */
export function autoMatch(filaments: readonly JobFilament[], slots: readonly ToolSlot[]): number[] {
  const pairs = filaments
    .slice(0, TOOL_COUNT)
    .flatMap((filament, index) =>
      slots.map((slot, tool) => ({ index, tool, score: score(filament, slot) })),
    )
    .sort((a, b) => a.score - b.score || a.index - b.index || a.tool - b.tool);
  const map: number[] = [];
  const taken = new Set<number>();
  for (const { index, tool } of pairs) {
    if (map[index] !== undefined || taken.has(tool)) continue;
    map[index] = tool;
    taken.add(tool);
  }
  return map;
}

/** Choosing a tool another filament holds swaps the two, so tools stay unique. */
export function assignTool(map: readonly number[], index: number, tool: number): number[] {
  const next = [...map];
  const holder = next.indexOf(tool);
  if (holder >= 0) next[holder] = next[index];
  next[index] = tool;
  return next;
}
