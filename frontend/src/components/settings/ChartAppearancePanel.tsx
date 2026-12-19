import { useRef, useState } from "react";
import { Button, OptionButton } from "../ui/Button.js";
import { SegmentedControl } from "../ui/Choice.js";
import { InlineAlert } from "../ui/Display.js";
import { Field, Input, Select } from "../ui/Field.js";
import { Icon } from "../icons/Icon.js";
import type { IconName } from "../icons/Icon.js";
import type {
    AppearanceTargets,
    ChartSettings,
    ChartTheme,
    PriceBoxSizeMode,
} from "../../features/settings/chartAppearanceSettings.js";
import { useCellChartTheme } from "../../features/settings/chartAppearanceSettings.js";
import { marketColorsForScheme } from "../../chart-adapter/chartPalette.js";
import {
    LOCALE_OPTIONS,
    normalizeLocale,
    setLocaleAsync,
    t,
    type LocaleId,
    type MessageKey,
} from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";

interface ThemeOption {
    value: ChartTheme;
    icon: IconName;
    labelKey: MessageKey;
}

const THEME_OPTIONS: ThemeOption[] = [
    { value: "dark", icon: "moon", labelKey: "settings.appearance.theme.dark" },
    { value: "light", icon: "sun", labelKey: "settings.appearance.theme.light" },
    { value: "system", icon: "contrast", labelKey: "settings.appearance.theme.system" },
    { value: "custom", icon: "palette", labelKey: "settings.appearance.theme.custom" },
];

// The app theme has no custom background; custom backgrounds belong to individual charts.
const APP_THEME_OPTIONS = THEME_OPTIONS.filter((option) => option.value !== "custom");

function priceBoxSizeMode(value: string): PriceBoxSizeMode {
    return value === "traditional" ? "traditional" : "atr";
}

export interface ChartAppearancePanelProps {
    appearanceScope?: "chart" | "application";
    /** Present when opened from a chart: the app theme and colours go to the app; charts set their own appearance in their menu. */
    appearanceTargets?: AppearanceTargets;
    settings: ChartSettings;
    onUpdate(settings: ChartSettings): void;
}

const GREEN = '#22c55e';
const RED = '#ef4444';
const sameColor = (a: string | undefined, b: string) => String(a || '').toLowerCase() === b;

export default function ChartAppearancePanel({ settings, onUpdate, appearanceScope = "application", appearanceTargets }: ChartAppearancePanelProps) {
    useLocale();
    const [loadingLocale, setLoadingLocale] = useState(false);
    const [localeError, setLocaleError] = useState(false);
    const latest = useRef({ settings, onUpdate });
    latest.current = { settings, onUpdate };
    const handleUpdate = <K extends keyof ChartSettings>(key: K, value: ChartSettings[K]) => {
        onUpdate({ ...settings, [key]: value });
    };
    const handleLocaleChange = (locale: LocaleId) => {
        setLoadingLocale(true);
        setLocaleError(false);
        void setLocaleAsync(locale).then((activeLocale) => {
            if (activeLocale === locale) {
                latest.current.onUpdate({ ...latest.current.settings, locale });
            }
        }).catch(() => setLocaleError(true)).finally(() => setLoadingLocale(false));
    };
    // Hosts that have not adopted appearance targets keep the older combined chart picker.
    const legacyChartScope = !appearanceTargets && appearanceScope === "chart";
    const application = appearanceTargets?.application;
    const appTheme = application ? application.theme : settings.theme;
    const appColors = application
        ? { upColor: application.upColor, downColor: application.downColor }
        : { upColor: settings.upColor, downColor: settings.downColor };
    const setAppTheme = (theme: ChartTheme) => (application ? application.update({ theme }) : handleUpdate("theme", theme));
    const setAppColors = (colors: Partial<Pick<ChartSettings, "upColor" | "downColor">>) => (
        application ? application.update(colors) : onUpdate({ ...settings, ...colors })
    );
    const themeOptions = legacyChartScope ? THEME_OPTIONS : APP_THEME_OPTIONS;
    const workspace = appearanceTargets?.workspace;
    // The swatches show what the application theme draws: on light the default pair is one step deeper.
    const shownColors = marketColorsForScheme(appColors, useCellChartTheme(appTheme, "dark") === "light" ? "light" : "dark");
    // Editing one colour of a pair shown deeper keeps the other as shown, so it does not jump back.
    const setShownColor = (key: "upColor" | "downColor", value: string) => setAppColors({ ...shownColors, [key]: value });
    const greenUpActive = sameColor(appColors.upColor, GREEN) && sameColor(appColors.downColor, RED);
    const redUpActive = sameColor(appColors.upColor, RED) && sameColor(appColors.downColor, GREEN);

    return (
        <>
            <div className="st-group">
                <div className="st-group-title">{t("settings.language.title")}</div>
                <div className="st-group-desc">{t("settings.language.description")}</div>
                <Select
                    value={normalizeLocale(settings.locale)}
                    disabled={loadingLocale}
                    aria-busy={loadingLocale}
                    onChange={(event) => handleLocaleChange(normalizeLocale(event.target.value))}
                    aria-label={t("settings.language.title")}
                    data-settings-locale="true"
                >
                    {LOCALE_OPTIONS.map((option) => (
                        <option key={option.id} value={option.id}>{option.nativeLabel}</option>
                    ))}
                </Select>
                {localeError && <InlineAlert tone="danger" action={<Button size="sm" onClick={() => window.location.reload()}>{t("settings.language.reload")}</Button>}>
                    {t("settings.language.loadFailed")}
                </InlineAlert>}
            </div>

            <div className="st-group">
                <div className="st-group-title">{t("settings.appearance.themeTitle")}</div>
                <div className="st-group-desc">{t(legacyChartScope ? "settings.appearance.cellThemeDescription" : "settings.appearance.themeDescription")}</div>
                <div className="st-theme-grid st-appearance-theme-grid">
                    {themeOptions.map((theme) => (
                        <OptionButton
                            key={theme.value}
                            className="st-theme-card"
                            selected={appTheme === theme.value}
                            onClick={() => setAppTheme(theme.value)}
                        >
                            <span className="st-theme-icon"><Icon name={theme.icon} size={22} /></span>
                            <span className="st-theme-label">{t(theme.labelKey)}</span>
                        </OptionButton>
                    ))}
                </div>
            </div>

            {/* Charts with a header menu set their own appearance there; Settings only counts them. */}
            {workspace && workspace.overrides > 0 && (
                <div className="st-group" data-settings-chart-overrides={workspace.overrides}>
                    <div className="st-chart-overrides">
                        <span>{t("chartAppearance.overrides", { count: workspace.overrides })}</span>
                        <Button size="sm" onClick={workspace.resetAll}>{t("chartAppearance.resetAll")}</Button>
                    </div>
                </div>
            )}

            {legacyChartScope && settings.theme === 'custom' && (
                <div className="st-group">
                    <div className="st-group-title">{t("settings.appearance.customBg")}</div>
                    <div className="st-color-row">
                        <input
                            type="color"
                            value={settings.customBg}
                            onChange={(event) => handleUpdate('customBg', event.target.value)}
                        />
                        <code className="st-color-code">{settings.customBg}</code>
                    </div>
                </div>
            )}

            <div className="st-group">
                <div className="st-group-title">{t("settings.appearance.colorScheme")}</div>
                <div className="st-group-desc">{t("settings.appearance.colorSchemeDescription")}</div>
                <SegmentedControl
                    label={t("settings.appearance.colorScheme")}
                    value={greenUpActive ? "green-up" : redUpActive ? "red-up" : "custom"}
                    onChange={(next) => setAppColors(next === "red-up" ? { upColor: RED, downColor: GREEN } : { upColor: GREEN, downColor: RED })}
                    options={[
                        { value: "green-up", label: <span className="st-color-pair"><span className="st-dot-green">{t("settings.appearance.greenUp")}</span><span className="st-dot-red">{t("settings.appearance.redDown")}</span></span> },
                        { value: "red-up", label: <span className="st-color-pair"><span className="st-dot-red">{t("settings.appearance.redUp")}</span><span className="st-dot-green">{t("settings.appearance.greenDown")}</span></span> },
                    ]}
                />
                <div className="st-custom-colors">
                    <div className="st-color-item">
                        <span>{t("settings.appearance.upColor")}</span>
                        <div className="st-color-row">
                            <input
                                type="color"
                                value={shownColors.upColor}
                                onChange={(event) => setShownColor("upColor", event.target.value)}
                            />
                            <code className="st-color-code">{shownColors.upColor}</code>
                        </div>
                    </div>
                    <div className="st-color-item">
                        <span>{t("settings.appearance.downColor")}</span>
                        <div className="st-color-row">
                            <input
                                type="color"
                                value={shownColors.downColor}
                                onChange={(event) => setShownColor("downColor", event.target.value)}
                            />
                            <code className="st-color-code">{shownColors.downColor}</code>
                        </div>
                    </div>
                </div>
            </div>

            {settings.chartType === 'renko' && (
                <div className="st-group">
                    <div className="st-group-title">{t("settings.appearance.renkoTitle")}</div>
                    <div className="st-group-desc">
                        {t("settings.appearance.renkoDescription")}
                    </div>
                    <Field label={t("settings.appearance.boxSizeMode")}>
                        <Select
                            value={settings.renkoBoxSizeMode || 'atr'}
                            onChange={(event) => handleUpdate('renkoBoxSizeMode', priceBoxSizeMode(event.target.value))}
                        >
                            <option value="atr">{t("settings.appearance.atrAuto")}</option>
                            <option value="traditional">{t("settings.appearance.traditionalBox")}</option>
                        </Select>
                    </Field>
                    {(settings.renkoBoxSizeMode || 'atr') === 'atr' ? (
                        <Field label={t("settings.appearance.atrLength")}>
                            <Input
                                type="number"
                                min="2"
                                max="500"
                                step="1"
                                value={settings.renkoAtrLength || 14}
                                onChange={(event) => handleUpdate('renkoAtrLength', Number(event.target.value))}
                            />
                        </Field>
                    ) : (
                        <Field label={t("settings.appearance.fixedBox")}>
                            <Input
                                type="number"
                                min="0"
                                step="any"
                                value={settings.renkoBoxSize || 1}
                                onChange={(event) => handleUpdate('renkoBoxSize', Number(event.target.value))}
                            />
                        </Field>
                    )}
                    <div className="st-group-desc">
                        {t("settings.appearance.renkoFooter")}
                    </div>
                </div>
            )}

            {settings.chartType === 'point-and-figure' && (
                <div className="st-group">
                    <div className="st-group-title">{t("settings.appearance.pointFigureTitle")}</div>
                    <div className="st-group-desc">
                        {t("settings.appearance.pointFigureDescription")}
                    </div>
                    <Field label={t("settings.appearance.pointFigureBoxMode")}>
                        <Select
                            value={settings.pointFigureBoxSizeMode || 'atr'}
                            onChange={(event) => handleUpdate('pointFigureBoxSizeMode', priceBoxSizeMode(event.target.value))}
                        >
                            <option value="atr">{t("settings.appearance.atrAuto")}</option>
                            <option value="traditional">{t("settings.appearance.traditionalPointFigureBox")}</option>
                        </Select>
                    </Field>
                    {(settings.pointFigureBoxSizeMode || 'atr') === 'atr' ? (
                        <Field label={t("settings.appearance.atrLength")}>
                            <Input
                                type="number"
                                min="2"
                                max="500"
                                step="1"
                                value={settings.pointFigureAtrLength || 14}
                                onChange={(event) => handleUpdate('pointFigureAtrLength', Number(event.target.value))}
                            />
                        </Field>
                    ) : (
                        <Field label={t("settings.appearance.fixedPointFigureBox")}>
                            <Input
                                type="number"
                                min="0"
                                step="any"
                                value={settings.pointFigureBoxSize || 1}
                                onChange={(event) => handleUpdate('pointFigureBoxSize', Number(event.target.value))}
                            />
                        </Field>
                    )}
                    <Field label={t("settings.appearance.reversalBoxes")}>
                        <Input
                            type="number"
                            min="1"
                            max="100"
                            step="1"
                            value={settings.pointFigureReversalAmount || 3}
                            onChange={(event) => handleUpdate('pointFigureReversalAmount', Number(event.target.value))}
                        />
                    </Field>
                    <div className="st-group-desc">
                        {t("settings.appearance.pointFigureFooter")}
                    </div>
                </div>
            )}

            {settings.chartType === 'kagi' && (
                <div className="st-group">
                    <div className="st-group-title">{t("settings.appearance.kagiTitle")}</div>
                    <div className="st-group-desc">
                        {t("settings.appearance.kagiDescription")}
                    </div>
                    <Field label={t("settings.appearance.reversalDistance")}>
                        <Select
                            value={settings.kagiReversalMode || 'atr'}
                            onChange={(event) => handleUpdate('kagiReversalMode', priceBoxSizeMode(event.target.value))}
                        >
                            <option value="atr">{t("settings.appearance.atrAuto")}</option>
                            <option value="traditional">{t("settings.appearance.traditionalDistance")}</option>
                        </Select>
                    </Field>
                    {(settings.kagiReversalMode || 'atr') === 'atr' ? (
                        <Field label={t("settings.appearance.atrLength")}>
                            <Input
                                type="number"
                                min="2"
                                max="500"
                                step="1"
                                value={settings.kagiAtrLength || 14}
                                onChange={(event) => handleUpdate('kagiAtrLength', Number(event.target.value))}
                            />
                        </Field>
                    ) : (
                        <Field label={t("settings.appearance.fixedReversalDistance")}>
                            <Input
                                type="number"
                                min="0"
                                step="any"
                                value={settings.kagiReversalAmount || 1}
                                onChange={(event) => handleUpdate('kagiReversalAmount', Number(event.target.value))}
                            />
                        </Field>
                    )}
                    <div className="st-group-desc">
                        {t("settings.appearance.kagiFooter")}
                    </div>
                </div>
            )}

            {settings.chartType === 'line-break' && (
                <div className="st-group">
                    <div className="st-group-title">{t("settings.appearance.lineBreakTitle")}</div>
                    <div className="st-group-desc">
                        {t("settings.appearance.lineBreakDescription")}
                    </div>
                    <Field label={t("settings.appearance.lineBreakCount")}>
                        <Input
                            type="number"
                            min="1"
                            max="50"
                            step="1"
                            value={settings.lineBreakNumberOfLines || 3}
                            onChange={(event) => handleUpdate('lineBreakNumberOfLines', Number(event.target.value))}
                        />
                    </Field>
                    <div className="st-group-desc">
                        {t("settings.appearance.lineBreakFooter")}
                    </div>
                </div>
            )}

            <div className="st-group">
                <div className="st-group-title">{t("settings.appearance.timezoneTitle")}</div>
                <div className="st-group-desc">{t("settings.appearance.timezoneDescription")}</div>
                <Select
                    aria-label={t("settings.appearance.timezoneTitle")}
                    value={settings.timezone || 'Local'}
                    onChange={(event) => handleUpdate('timezone', event.target.value)}
                >
                    <option value="Local">{t("settings.appearance.timezoneLocal")}</option>
                    <optgroup label={t("settings.appearance.timezoneCommon")}>
                        <option value="UTC">{t("settings.appearance.timezoneUtc")}</option>
                        <option value="America/New_York">{t("settings.appearance.timezoneNewYork")}</option>
                        <option value="Europe/London">{t("settings.appearance.timezoneLondon")}</option>
                        <option value="Asia/Shanghai">{t("settings.appearance.timezoneShanghai")}</option>
                        <option value="Asia/Tokyo">{t("settings.appearance.timezoneTokyo")}</option>
                        <option value="Asia/Singapore">{t("settings.appearance.timezoneSingapore")}</option>
                        <option value="Asia/Hong_Kong">{t("settings.appearance.timezoneHongKong")}</option>
                    </optgroup>
                    <optgroup label={t("settings.appearance.timezoneAll")}>
                        {Intl.supportedValuesOf('timeZone').map((timezone) => (
                            <option key={timezone} value={timezone}>{timezone.replace('_', ' ')}</option>
                        ))}
                    </optgroup>
                </Select>
            </div>
        </>
    );
}
