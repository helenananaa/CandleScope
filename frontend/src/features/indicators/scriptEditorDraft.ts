import type { IndicatorParams } from "./indicatorTypes.js";

/** Keep each language's source separate, including an intentionally empty draft. */
export interface ScriptEditorDraft {
  initialSource: string | null;
  sources: Readonly<Record<string, string>>;
}

export function createScriptEditorDraft(source: string | undefined, saved: boolean): ScriptEditorDraft {
  return { initialSource: saved || source ? source ?? "" : null, sources: {} };
}

export function scriptEditorSource(draft: ScriptEditorDraft, language: string, starter: string): string {
  return draft.sources[language] ?? draft.initialSource ?? starter;
}

export function editScriptEditorSource(draft: ScriptEditorDraft, language: string, source: string): ScriptEditorDraft {
  if (!language) return { ...draft, initialSource: source };
  return { initialSource: null, sources: { ...draft.sources, [language]: source } };
}

export function switchScriptEditorLanguage(
  draft: ScriptEditorDraft, currentLanguage: string, currentSource: string,
  nextLanguage: string, nextStarter: string,
): ScriptEditorDraft {
  const sources = { ...draft.sources, [currentLanguage]: currentSource };
  return { initialSource: null, sources: { ...sources, [nextLanguage]: sources[nextLanguage] ?? nextStarter } };
}

/** The code up to the last input, without comments and the title: equal means equal inputs. */
function pineInputSignature(source: string): string {
  const code = source.replace(/\/\/[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g,
    (token) => token.replace(/[^\n]/g, " "));
  const calls = /(?<![\w.])input(?:\.\w+)?\s*\(/g;
  let end = 0;
  for (const call of code.matchAll(calls)) {
    let offset = call.index + call[0].length;
    let depth = 1;
    for (; offset < code.length && depth > 0; offset += 1) {
      if (code[offset] === "(") depth += 1;
      if (code[offset] === ")") depth -= 1;
    }
    const lineEnd = code.indexOf("\n", offset);
    end = Math.max(end, lineEnd < 0 ? code.length : lineEnd);
  }
  return source.slice(0, end)
    .replace(/\/\/[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g, (token) => token.startsWith("//") ? "" : token)
    .replace(/^(\s*indicator\s*\(\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')/m, "$1")
    .replace(/\s+/g, " ").trim();
}

export function pineParamsForEditedSource(
  previous: string, source: string, params: IndicatorParams,
): IndicatorParams {
  if (previous === source) return params;
  const signature = pineInputSignature(source);
  if (signature && signature === pineInputSignature(previous)) return params;
  return Object.fromEntries(Object.entries(params).filter(([key]) => !/^\d+$/.test(key)));
}
