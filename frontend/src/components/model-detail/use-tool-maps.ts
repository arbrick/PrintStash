import { useState } from "react";
import { useQueries, useQuery } from "@tanstack/react-query";

import { printerMaterialsOptions } from "@/features/printers/materials";
import { uiText } from "@/lib/locale";
import {
  assignTool,
  autoMatch,
  jobFilaments,
  TOOL_COUNT,
  toolSlots,
  type JobFilament,
  type ToolSlot,
} from "@/lib/tool-map";
import type { CompatibilityRead, PrinterRead } from "@/types";

export interface PrinterToolMap {
  printer: PrinterRead;
  filaments: JobFilament[];
  slots: ToolSlot[];
  /** Null when there is nothing to send: still loading, blocked, or unlisted filaments. */
  toolMap: number[] | null;
  draft: number[];
  blocked: string | null;
}

/** Mappings for the targeted printers that map toolheads; empty for every other flow. */
export function useToolMaps(
  fileId: number,
  targets: readonly PrinterRead[],
  checkCompatibility: (fileId: number, printerIds: number[]) => Promise<CompatibilityRead>,
) {
  const printers = targets.filter((printer) => printer.provider_variant === "snapmaker_u1");
  const [edits, setEdits] = useState<Record<string, number[]>>({});
  const requirements = useQuery({
    queryKey: ["tool-map-requirements", fileId],
    queryFn: () => checkCompatibility(fileId, [printers[0].id]),
    enabled: printers.length > 0 && fileId > 0,
    retry: false,
  });
  const materials = useQueries({
    queries: printers.map((printer) => ({
      ...printerMaterialsOptions(printer.id),
      refetchOnMount: "always" as const,
    })),
  });
  const filaments = jobFilaments(requirements.data?.requirements ?? []);

  const maps: PrinterToolMap[] = printers.map((printer, position) => {
    const state = materials[position];
    const slots = toolSlots(state.data?.slots ?? []);
    const edit = edits[`${fileId}:${printer.id}`];
    const draft = !state.data
      ? []
      : edit?.length === filaments.length
        ? edit
        : autoMatch(filaments, slots);
    const blocked =
      (!requirements.data && requirements.isError) || (!state.data && state.isError)
        ? uiText("Couldn’t load the toolhead mapping.")
        : requirements.isPending || state.isPending
          ? uiText("Loading toolhead mapping…")
          : filaments.length > TOOL_COUNT
            ? uiText("This file uses more than 4 filaments.")
            : draft.some((tool) => slots[tool].state !== "loaded")
              ? uiText("A filament is mapped to an empty toolhead.")
              : null;
    return {
      printer,
      filaments,
      slots,
      draft,
      blocked,
      toolMap: blocked === null && filaments.length > 0 ? draft : null,
    };
  });

  return {
    maps,
    blocked: maps.find((map) => map.blocked !== null)?.blocked ?? null,
    forPrinter: (printerId: number) =>
      maps.find((map) => map.printer.id === printerId)?.toolMap ?? null,
    assign: (map: PrinterToolMap, index: number, tool: number) =>
      setEdits((current) => ({
        ...current,
        [`${fileId}:${map.printer.id}`]: assignTool(map.draft, index, tool),
      })),
  };
}
