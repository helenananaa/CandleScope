import type { Ref } from "react";

/** The one opaque iframe gateway for unified plugin pages. */
export function OpaquePluginFrame({ src, title, height = 360, frameRef, onLoad, onFocus, onBlur }: {
  src: string; title: string; height?: number; frameRef?: Ref<HTMLIFrameElement>;
  onLoad?: () => void; onFocus?: () => void; onBlur?: () => void;
}) {
  return <iframe ref={frameRef} className="plugin-sandbox-frame" src={src} title={title}
    sandbox="allow-scripts" allow="" credentialless="" loading="eager" referrerPolicy="no-referrer"
    style={{ height }} onLoad={onLoad} onFocus={onFocus} onBlur={onBlur} />;
}
