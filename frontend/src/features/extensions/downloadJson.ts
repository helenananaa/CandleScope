export function downloadJson(name: string, data: unknown, compact = false) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, compact ? 0 : 2) + "\n"], { type: "application/json" }));
  try {
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = name;
    anchor.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
