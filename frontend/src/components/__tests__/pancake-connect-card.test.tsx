/*
 * The admin's PancakeSlicer settings. The token is write-only, and a save must
 * carry the ETag it was read with and only what the admin changed.
 */
import "@testing-library/jest-dom/vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PancakeConnectCard } from "@/components/pancake-connect-card";
import type { PancakeConfig } from "@/lib/api/pancake";
import { json, renderApp, type RouteTable } from "@/test-support/render";

const CONFIG: PancakeConfig = {
  configured: true,
  url: "http://pancake:6868",
  has_token: true,
  printer: null,
  process: null,
  import_mode: "ask",
  reachable: true,
  checked_at: null,
  error: null,
};

function saved(config: PancakeConfig, version: number) {
  return new Response(JSON.stringify(config), {
    headers: { "content-type": "application/json", ETag: `"vault-config-v${version}"` },
  });
}

function renderCard(routes: RouteTable = {}, canEdit = true) {
  return renderApp(<PancakeConnectCard canEdit={canEdit} />, {
    routes: { "GET /api/v1/integrations/pancake": saved(CONFIG, 1), ...routes },
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("PancakeConnectCard", () => {
  it("asks nothing of the server for a member", () => {
    const view = renderCard({}, false);

    expect(screen.getByText("Only an administrator can configure PancakeSlicer.")).toBeVisible();
    expect(view.requests()).toEqual([]);
  });

  it("saves only what changed, conditionally", async () => {
    const user = userEvent.setup();
    const view = renderCard({
      "PUT /api/v1/integrations/pancake": saved({ ...CONFIG, printer: "U1" }, 2),
    });
    await user.type(await screen.findByLabelText("Printer preset"), "U1");

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(view.requestsWithMethod("PUT")).toHaveLength(1));
    expect(JSON.parse(view.lastBody())).toEqual({ printer: "U1" });
    const call = vi.mocked(fetch).mock.calls.find(([, init]) => init?.method === "PUT");
    expect(new Headers(call?.[1]?.headers).get("If-Match")).toBe('"vault-config-v1"');
  });

  it("saves the print profile next to the printer", async () => {
    const user = userEvent.setup();
    const view = renderCard({
      "PUT /api/v1/integrations/pancake": saved({ ...CONFIG, process: "0.20mm Standard" }, 2),
    });
    await user.type(await screen.findByLabelText("Print profile"), "0.20mm Standard");

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(view.requestsWithMethod("PUT")).toHaveLength(1));
    expect(JSON.parse(view.lastBody())).toEqual({ process: "0.20mm Standard" });
  });

  it("shows why the server is unusable", async () => {
    renderCard({
      "GET /api/v1/integrations/pancake": saved({ ...CONFIG, error: "pancake_auth_failed" }, 1),
    });

    expect(await screen.findByText("PancakeSlicer rejected the access token.")).toBeVisible();
  });

  it("blocks another save after a conflict until the latest values are loaded", async () => {
    const user = userEvent.setup();
    renderCard({
      "PUT /api/v1/integrations/pancake": json({ detail: "edit_conflict" }, 412),
    });
    await user.type(await screen.findByLabelText("Printer preset"), "U1");

    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
