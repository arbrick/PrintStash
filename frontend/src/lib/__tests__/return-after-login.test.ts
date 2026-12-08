/* A login may restore only an ingest deep link, never an arbitrary or off-site address. */
import { beforeEach, describe, expect, it } from "vitest";

import { rememberReturnPath, takeReturnPath } from "@/lib/return-after-login";

beforeEach(() => sessionStorage.clear());

describe("return after login", () => {
  it("restores an ingest link exactly once", () => {
    rememberReturnPath("/ingest/abc123?then=print");

    expect(takeReturnPath()).toBe("/ingest/abc123?then=print");
    expect(takeReturnPath()).toBe("/");
  });

  it.each(["/settings", "//evil.example", "/ingest/a/../../x", "https://evil.example/ingest/a"])(
    "does not restore %s",
    (path) => {
      rememberReturnPath(path);

      expect(takeReturnPath()).toBe("/");
    },
  );
});
