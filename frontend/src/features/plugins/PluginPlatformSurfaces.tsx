import { OverlayLayer } from "../../components/ui/Overlays.js";
import { Button, Field, IconButton, InlineAlert, OptionButton, Textarea } from "../../components/ui/index.js";
import React, { useEffect, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import type {
  JsonValue,
  PluginCommandContribution,
  PluginPlatformNotice,
  PluginPlatformRuntime,
} from "./pluginPlatformTypes.js";
import { Icon } from "../../components/icons/Icon.js";

export { PluginSettingsPanel } from "./PluginCenter.js";

export class PluginUiErrorBoundary extends React.Component<
  React.PropsWithChildren,
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: Error): void {
    console.error("Plugin UI failed safely", error);
  }

  render() {
    return this.state.failed
      ? <div className="plugin-ui-fallback" role="alert">{t("plugin.host.uiUnavailable")}</div>
      : this.props.children;
  }
}

function Modal({ title, onClose, children, testId }: React.PropsWithChildren<{
  title: string;
  onClose(): void;
  testId: string;
}>) {
  const element = useRef<HTMLElement>(null);
  // The overlay layer handles Escape, focus (into the dialog and back) and Tab.
  return (
    <OverlayLayer kind="modal" onClose={onClose} initialFocusRef={element}>
    <div className="plugin-modal-overlay" role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose();
    }}>
      <section className="plugin-modal" role="dialog" aria-modal="true" aria-label={title} data-testid={testId} ref={element} tabIndex={-1}>
        <header><h2>{title}</h2><IconButton size="sm" label={t("plugin.host.close")} icon={<Icon name="close" size={14} />} onClick={onClose} data-overlay-close="" /></header>
        <div className="plugin-modal-body">{children}</div>
      </section>
    </div>
    </OverlayLayer>
  );
}

function UnifiedCommandForm({ command, runtime }: { command: PluginCommandContribution; runtime: PluginPlatformRuntime }) {
  const [source, setSource] = useState(() => JSON.stringify(command.exampleInput ?? {}, null, 2));
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<string | null>(null);

  async function run() {
    setError("");
    setResult(null);
    let input: unknown;
    try {
      input = JSON.parse(source, (_key, value: unknown) => {
        if (typeof value === "number" && !Number.isFinite(value)) throw new Error();
        return value;
      });
    } catch {
      setError(t("native.parametersInvalid"));
      return;
    }
    if (!input || typeof input !== "object" || Array.isArray(input)) {
      setError(t("native.parametersInvalid"));
      return;
    }
    setRunning(true);
    try {
      const value = await runtime.actions.invokeCommand(command.id, input as Record<string, JsonValue>);
      setResult(JSON.stringify(value, null, 2));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : t("plugin.host.operationFailed"));
    } finally {
      setRunning(false);
    }
  }

  return <form className="plugin-unified-command" onSubmit={(event) => { event.preventDefault(); void run(); }}>
    <Field label={t("native.parameters")}>
      <Textarea rows={8} value={source} spellCheck={false} disabled={running}
        onChange={(event) => { setSource(event.target.value); setResult(null); setError(""); }} />
    </Field>
    <Button type="submit" size="sm" variant="primary" disabled={running || !runtime.view.managementAvailable}>
      {running ? t("plugin.host.running") : t("plugin.host.runCommand")}
    </Button>
    {error && <InlineAlert tone="danger">{error}</InlineAlert>}
    {result !== null && <>
      <small role="status">{t("plugin.notice.commandCompleted")}</small>
      <pre className="plugin-unified-command-result">{result}</pre>
    </>}
  </form>;
}

function CommandPalette({ runtime }: { runtime: PluginPlatformRuntime }) {
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const commands = runtime.view.registries.commandPalette.filter((item) => item.title.toLowerCase().includes(query.toLowerCase()));
  const selected = runtime.view.registries.commandPalette.find((item) => item.id === selectedId) ?? null;
  useEffect(() => {
    if (!runtime.view.paletteOpen) {
      setQuery("");
      setSelectedId(null);
    }
  }, [runtime.view.paletteOpen]);
  if (!runtime.view.paletteOpen) return null;
  return (
    <Modal title={t("plugin.host.paletteTitle")} onClose={runtime.actions.closePalette} testId="plugin-command-palette">
      <input autoFocus className="plugin-command-search" placeholder={t("plugin.host.searchCommands")} value={query} onChange={(event) => setQuery(event.target.value)} />
      <div className="plugin-command-layout">
        <nav>
          {commands.map((command) => (
            <OptionButton
              variant="row"
              key={command.id}
              selected={selectedId === command.id}
              onClick={() => setSelectedId(command.id)}
            >
              <strong>{command.title}</strong><small>{command.id}</small>
            </OptionButton>
          ))}
        </nav>
        <div className="plugin-command-form">
          {!selected && <p>{t("plugin.host.selectCommand")}</p>}
          {selected?.unifiedTarget && (
            <UnifiedCommandForm key={`${selected.id}/${selected.unifiedTarget.instanceId}`} command={selected} runtime={runtime} />
          )}
        </div>
      </div>
    </Modal>
  );
}

function platformNoticeText(notice: PluginPlatformNotice): string {
  if (notice.code === "PLUGIN_TRADING_FOUNDATION_RETIRED") {
    return notice.paths.length
      ? t("plugin.notice.tradingRetired", { paths: notice.paths.join(", ") })
      : t("plugin.notice.tradingRetiredNoFiles");
  }
  return notice.message;
}

// Platform notices are startup facts. Once dismissed they stay dismissed for this page,
// even when another chart becomes active and mounts its own copy of these surfaces.
const dismissedPlatformNotices = new Set<string>();

export default function PluginPlatformSurfaces({ runtime }: { runtime: PluginPlatformRuntime }) {
  useLocale();
  const [dismissedNotices, setDismissedNotices] = useState<ReadonlySet<string>>(() => new Set(dismissedPlatformNotices));
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "p" && runtime.view.registries.commandPalette.length) {
        event.preventDefault();
        runtime.actions.openPalette();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [runtime.actions, runtime.view.registries.commandPalette.length]);
  const platformError = runtime.view.error ? t("plugin.host.platformUnavailable", { error: runtime.view.error }) : null;
  const platformNotices = (runtime.view.catalog?.platform.notices ?? [])
    .filter((item) => !dismissedNotices.has(item.code));
  return (
    <PluginUiErrorBoundary>
      <CommandPalette runtime={runtime} />
      {platformError && <div className="plugin-platform-notice plugin-platform-error" role="alert" title={platformError}>{platformError}</div>}
      {platformNotices.map((item) => {
        const text = platformNoticeText(item);
        return <OptionButton variant="row" key={item.code} className="plugin-platform-notice" title={text} data-plugin-platform-notice={item.code}
          onClick={() => {
            dismissedPlatformNotices.add(item.code);
            setDismissedNotices((current) => new Set([...current, item.code]));
          }}>{text}</OptionButton>;
      })}
      {runtime.view.notice && (
        <OptionButton variant="row" className="plugin-platform-notice" title={runtime.view.notice} onClick={runtime.actions.clearNotice}>{runtime.view.notice}</OptionButton>
      )}
    </PluginUiErrorBoundary>
  );
}
