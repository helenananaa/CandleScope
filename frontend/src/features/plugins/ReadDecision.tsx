import { t } from "../../i18n/index.js";

export function ReadDecision({ remember, disabled, setRemember }:
  { remember: boolean; disabled: boolean; setRemember: (value: boolean) => void }) {
  return <select data-read-duration="" disabled={disabled} aria-label={t("unified.consent.remember")}
    value={remember ? "remember" : "once"} onChange={e => setRemember(e.target.value === "remember")}>
    <option value="once">{t("unified.consent.once")}</option>
    <option value="remember">{t("unified.consent.remember")}</option>
  </select>;
}
