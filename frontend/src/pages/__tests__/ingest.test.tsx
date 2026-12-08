/*
 * The page a slicer sends its user to. It follows one Job and must never turn
 * `then=print` into a print: a link from another application only preselects.
 */
import "@testing-library/jest-dom/vitest";
import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import IngestPage from "@/pages/ingest";
import { INGEST_TIMEOUT_MS } from "@/lib/ingest-timeout";
import { setEventSocketFactory, type EventSocket } from "@/lib/events";
import { aJob, aModel, aRevision } from "@/test-support/factories";
import { json, renderApp, type RouteTable } from "@/test-support/render";
import type { JobStatus } from "@/types";

class FakeSocket implements EventSocket {
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  send = vi.fn<(data: string) => void>();
  close = vi.fn<() => void>();
}

let socket: FakeSocket;

const MODEL = aModel({
  files: [aRevision({ id: 1, original_filename: "leg.gcode", gcode_revision_number: 3 })],
});

function renderIngest(job: Partial<JobStatus>, query = "", routes: RouteTable = {}) {
  return renderApp(<IngestPage />, {
    at: `/ingest/test-job${query}`,
    routePath: "/ingest/:jobId",
    routes: {
      "GET /api/v1/jobs/test-job": json(aJob(job)),
      "GET /api/v1/models/1": json(MODEL),
      "GET /api/v1/models/1/printer-files": json([]),
      ...routes,
    },
  });
}

function jobNotice() {
  act(() => {
    socket.onmessage?.({
      data: JSON.stringify({ type: "job", job_id: "test-job", state: "completed" }),
    });
  });
}

beforeEach(() => {
  socket = new FakeSocket();
  setEventSocketFactory(async () => {
    queueMicrotask(() => socket.onopen?.());
    return socket;
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("IngestPage", () => {
  it.each([
    ["queued", "Waiting for the ingest to start…"],
    ["running", "Adding the file to your library…"],
    ["interrupted", "Ingest interrupted. Retrying…"],
  ] as const)("keeps waiting on a %s job", async (state, text) => {
    renderIngest({ state, model_id: null, file_id: null });

    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("reads the job again when the events stream reports it", async () => {
    const view = renderIngest({ state: "running", model_id: null, file_id: null });
    await screen.findByText("Adding the file to your library…");

    view.route({ "GET /api/v1/jobs/test-job": json(aJob({ state: "completed" })) });
    jobNotice();

    expect(await screen.findByText("Saved to your library")).toBeInTheDocument();
  });

  it("shows the revision and a link to its model when saving", async () => {
    renderIngest({}, "?then=save");

    expect(await screen.findByText(/leg\.gcode · Rev 3/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open model" })).toHaveAttribute("href", "/models/1");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens the print dialog without submitting it", async () => {
    const view = renderIngest({}, "?then=print");

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(view.requestsWithMethod("POST")).toEqual([]);
  });

  it.each([
    ["failed", "orca_source_ref_invalid", "Ingest failed"],
    ["cancelled", null, "Ingest cancelled"],
  ] as const)("reports a %s job", async (state, error, heading) => {
    renderIngest({ state, error, model_id: null, file_id: null });

    expect(await screen.findByRole("alert")).toHaveTextContent(heading);
  });

  it("shows not found for an unknown or foreign job", async () => {
    renderIngest({}, "", { "GET /api/v1/jobs/test-job": json({ detail: "job_not_found" }, 404) });

    expect(await screen.findByText("Ingest not found")).toBeInTheDocument();
  });

  it("gives up after ten minutes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const view = renderIngest({ state: "running", model_id: null, file_id: null });
    await screen.findByText("Adding the file to your library…");

    await act(() => vi.advanceTimersByTimeAsync(INGEST_TIMEOUT_MS));

    expect(screen.getByRole("alert")).toHaveTextContent("after 10 minutes");
    const reads = view.requests().length;
    jobNotice();
    await waitFor(() => expect(view.requests()).toHaveLength(reads));
  });
});
