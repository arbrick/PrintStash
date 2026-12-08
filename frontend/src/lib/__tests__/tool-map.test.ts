/*
 * The deterministic filament-to-toolhead auto-match: material type first, then
 * nearest colour, never an empty toolhead while a loaded one is free.
 */
import { describe, expect, it } from "vitest";

import { assignTool, autoMatch, jobFilaments, toolSlots, type ToolSlot } from "@/lib/tool-map";
import type { MaterialSlotRead } from "@/types";

function loaded(material_type: string, color_hex: string | null): ToolSlot {
  return { state: "loaded", material_type, color_hex };
}

const EMPTY: ToolSlot = { state: "empty", material_type: null, color_hex: null };

// The mock-derived U1 query of the contract fixtures.
const FIXTURE = [
  loaded("PLA", "#F5F5F0"),
  loaded("PLA", "#1F2328"),
  loaded("PLA", "#C62D2D"),
  loaded("PETG", "#1C6FC6"),
];

describe("autoMatch", () => {
  it("matches the contract example", () => {
    const filaments = [
      { type: "PLA", color: "#1F2328" },
      { type: "PETG", color: "#1C6FC6" },
    ];
    expect(autoMatch(filaments, FIXTURE)).toEqual([1, 3]);
  });

  it("prefers the material type over a closer colour", () => {
    expect(autoMatch([{ type: " petg ", color: "#F5F5F0" }], FIXTURE)).toEqual([3]);
  });

  it("picks the nearest colour among toolheads of the same type", () => {
    expect(autoMatch([{ type: "PLA", color: "#D03030" }], FIXTURE)).toEqual([2]);
  });

  it("gives the better pair its toolhead first", () => {
    const filaments = [
      { type: "PLA", color: "#202020" },
      { type: "PLA", color: "#1F2328" },
    ];
    expect(autoMatch(filaments, FIXTURE)[1]).toBe(1);
  });

  it("breaks ties by the lower filament then the lower toolhead", () => {
    const unknown = { type: null, color: null };
    expect(autoMatch([unknown, unknown], FIXTURE)).toEqual([0, 1]);
  });

  it("uses a loaded toolhead of another type before an empty one", () => {
    const slots = [EMPTY, loaded("ABS", "#000000"), EMPTY, EMPTY];
    expect(autoMatch([{ type: "PLA", color: "#000000" }], slots)).toEqual([1]);
  });

  it("maps at most four filaments", () => {
    const filaments = Array.from({ length: 5 }, () => ({ type: "PLA", color: null }));
    expect(autoMatch(filaments, FIXTURE)).toHaveLength(4);
  });
});

describe("jobFilaments", () => {
  it("keeps unused filament indexes as unknown positions", () => {
    const requirement = { tool_index: 1, material_type: "PLA", color_hex: "#000000" };
    expect(jobFilaments([requirement])).toEqual([
      { type: null, color: null },
      { type: "PLA", color: "#000000" },
    ]);
  });
});

describe("toolSlots", () => {
  it("treats an unreported toolhead as empty", () => {
    const reported: MaterialSlotRead = {
      ...loaded("PLA", null),
      slot_key: "tool2",
      label: "Tool 3",
      tool_key: "tool2",
      source: "manual",
      confidence: "operator_set",
      material_brand: null,
      spool_id: null,
      spool_name: null,
      spool_filament_id: null,
      observed_at: null,
      stale: false,
    };
    expect(toolSlots([reported]).map((slot) => slot.state)).toEqual([
      "empty",
      "empty",
      "loaded",
      "empty",
    ]);
  });
});

describe("assignTool", () => {
  it("swaps with the filament already holding the toolhead", () => {
    expect(assignTool([1, 3], 0, 3)).toEqual([3, 1]);
  });

  it("takes a free toolhead without touching the others", () => {
    expect(assignTool([1, 3], 0, 0)).toEqual([0, 3]);
  });
});
