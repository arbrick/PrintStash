import { createFileRoute } from "@tanstack/react-router";
import { lazyImport } from "@/lib/lazy-component";

const Page = lazyImport(() => import("@/pages/ingest"));

export const Route = createFileRoute("/_app/ingest/$jobId")({ component: Page });
