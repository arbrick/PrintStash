"use client";

import { OptionPicker } from "@/components/ui/option-picker";
import { uiText } from "@/lib/locale";
import type { PrinterToolMap } from "./use-tool-maps";

export function ToolMapFields({
  maps,
  disabled,
  onAssign,
}: {
  maps: PrinterToolMap[];
  disabled: boolean;
  onAssign: (map: PrinterToolMap, index: number, tool: number) => void;
}) {
  return maps.map((map) => (
    <fieldset key={map.printer.id} className="space-y-2 rounded-md border border-border p-3">
      <legend className="px-1 text-sm font-medium">
        {uiText("Toolheads on {value1}", { value1: map.printer.name })}
      </legend>
      {map.blocked && (
        <p role="status" className="text-sm text-warning">
          {map.blocked}
        </p>
      )}
      {!map.blocked && map.filaments.length === 0 && (
        <p className="text-xs text-muted-foreground">
          {uiText("This file lists no filaments, so the printer's current mapping applies.")}
        </p>
      )}
      {map.draft.length === map.filaments.length &&
        map.draft.map((tool, index) => {
          const filament = map.filaments[index];
          return (
            <div key={index} className="flex min-w-0 items-end gap-2">
              <span
                aria-hidden
                className="mb-2.5 size-4 shrink-0 rounded-full border border-border"
                style={{ backgroundColor: filament.color ?? undefined }}
              />
              <div className="min-w-0 flex-1">
                <OptionPicker
                  label={[
                    uiText("Filament {value1}", { value1: String(index + 1) }),
                    filament.type,
                    filament.color,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                  disabled={disabled}
                  value={tool}
                  options={map.slots.map((slot, option) => ({
                    value: option,
                    label: [
                      uiText("Tool {value1}", { value1: String(option + 1) }),
                      slot.state === "loaded"
                        ? [slot.material_type, slot.color_hex].filter(Boolean).join(" ")
                        : uiText("Empty"),
                    ]
                      .filter(Boolean)
                      .join(" · "),
                  }))}
                  onChange={(value) => onAssign(map, index, value)}
                />
              </div>
            </div>
          );
        })}
    </fieldset>
  ));
}
