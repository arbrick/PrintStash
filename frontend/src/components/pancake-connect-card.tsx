"use client";

import { useId, useState, useSyncExternalStore } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { SETTINGS_FIELD } from "@/components/settings-controls";
import { Button } from "@/components/ui/button";
import { ErrorState } from "@/components/ui/error-state";
import { Localized } from "@/components/ui/localized";
import {
  getPancakeConfig,
  updatePancakeConfig,
  type PancakeConfigSnapshot,
  type PancakeImportMode,
} from "@/lib/api/pancake";
import { onAuthChange } from "@/lib/auth-store";
import { getErrorMessage, parseApiError, userMessage } from "@/lib/errors";
import { useUiLocale } from "@/lib/i18n";
import { uiText } from "@/lib/locale";
import { getSessionVersion } from "@/lib/session-transport";

const URL_EXAMPLE = "http://pancakeslicer:6868";

export function PancakeConnectCard({ canEdit }: { canEdit: boolean }) {
  useUiLocale();
  const session = useSyncExternalStore(onAuthChange, getSessionVersion, getSessionVersion);
  const query = useQuery({
    queryKey: ["pancake", "config", session],
    queryFn: ({ signal }) => getPancakeConfig({ signal }),
    enabled: canEdit,
    retry: false,
    // A dirty form keeps the ETag it started from.
    refetchOnWindowFocus: false,
  });

  return (
    <Localized>
      <div className="space-y-1 rounded-lg border border-border bg-card p-4 sm:p-5">
        {!canEdit ? (
          <p className="text-xs text-muted-foreground italic">
            {uiText("Only an administrator can configure PancakeSlicer.")}
          </p>
        ) : query.data ? (
          <PancakeForm
            key={`${session}:${query.data.etag}`}
            snapshot={query.data}
            reload={() => void query.refetch()}
          />
        ) : query.error ? (
          <ErrorState
            message={userMessage(query.error)}
            retryLabel={uiText("Retry")}
            onRetry={() => void query.refetch()}
          />
        ) : (
          <p className="text-sm text-muted-foreground">{uiText("Loading…")}</p>
        )}
      </div>
    </Localized>
  );
}

function PancakeForm({
  snapshot,
  reload,
}: {
  snapshot: PancakeConfigSnapshot;
  reload: () => void;
}) {
  const id = useId();
  const client = useQueryClient();
  const { config, etag } = snapshot;
  const [url, setUrl] = useState(config.url ?? "");
  const [token, setToken] = useState("");
  const [printer, setPrinter] = useState(config.printer ?? "");
  const [process, setProcess] = useState(config.process ?? "");
  const [mode, setMode] = useState<PancakeImportMode>(config.import_mode);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);

  async function save() {
    const session = getSessionVersion();
    setBusy(true);
    setError("");
    try {
      // Only what changed: an unchanged environment value must not become an override.
      const saved = await updatePancakeConfig(
        {
          url: url === (config.url ?? "") ? undefined : url.trim(),
          token: token || undefined,
          printer: printer === (config.printer ?? "") ? undefined : printer,
          process: process === (config.process ?? "") ? undefined : process,
          import_mode: mode === config.import_mode ? undefined : mode,
        },
        etag,
      );
      if (session !== getSessionVersion()) return;
      client.setQueryData(["pancake", "config", session], saved);
      void client.invalidateQueries({ queryKey: ["pancake", "status"] });
    } catch (e) {
      if (session !== getSessionVersion()) return;
      setError(userMessage(e));
      setConflict(parseApiError(e).status === 412);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <p className="text-sm text-muted-foreground" role="status">
        {!config.configured
          ? uiText("Not configured. Set an address and an access token.")
          : config.error
            ? getErrorMessage(config.error)
            : uiText("Connected")}
      </p>
      <div className="settings-preference-row">
        <label className="text-sm font-medium" htmlFor={`${id}-url`}>
          {uiText("Base URL")}
        </label>
        <input
          id={`${id}-url`}
          type="url"
          value={url}
          disabled={busy}
          onChange={(event) => setUrl(event.target.value)}
          placeholder={URL_EXAMPLE}
          className={SETTINGS_FIELD}
        />
      </div>
      <div className="settings-preference-row">
        <label className="text-sm font-medium" htmlFor={`${id}-token`}>
          {uiText("Access token")}
        </label>
        <input
          id={`${id}-token`}
          type="password"
          autoComplete="off"
          value={token}
          disabled={busy}
          onChange={(event) => setToken(event.target.value)}
          placeholder={config.has_token ? "********" : undefined}
          className={SETTINGS_FIELD}
        />
      </div>
      <div className="settings-preference-row">
        <label className="text-sm font-medium" htmlFor={`${id}-printer`}>
          {uiText("Printer preset")}
        </label>
        <input
          id={`${id}-printer`}
          value={printer}
          disabled={busy}
          maxLength={255}
          onChange={(event) => setPrinter(event.target.value)}
          className={SETTINGS_FIELD}
        />
      </div>
      <div className="settings-preference-row">
        <label className="text-sm font-medium" htmlFor={`${id}-process`}>
          {uiText("Print profile")}
        </label>
        <input
          id={`${id}-process`}
          value={process}
          disabled={busy}
          maxLength={255}
          onChange={(event) => setProcess(event.target.value)}
          className={SETTINGS_FIELD}
        />
      </div>
      <div className="settings-preference-row">
        <label className="text-sm font-medium" htmlFor={`${id}-mode`}>
          {uiText("Import mode")}
        </label>
        <select
          id={`${id}-mode`}
          value={mode}
          disabled={busy}
          onChange={(event) => {
            const next = event.target.value;
            if (next === "ask" || next === "objects" || next === "settings") setMode(next);
          }}
          className={SETTINGS_FIELD}
        >
          <option value="ask">{uiText("Ask every time")}</option>
          <option value="objects">{uiText("Objects only")}</option>
          <option value="settings">{uiText("Objects and project settings")}</option>
        </select>
      </div>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2 pt-3">
        {conflict && (
          <Button type="button" variant="outline" size="sm" onClick={reload}>
            {uiText("library.useLatest")}
          </Button>
        )}
        <Button type="submit" size="sm" loading={busy} disabled={busy || conflict}>
          {uiText("Save")}
        </Button>
      </div>
    </form>
  );
}
