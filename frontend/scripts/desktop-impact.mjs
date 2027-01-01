/** Drive only the documented uninstall action for this disposable test profile. */
import assert from "node:assert/strict";

export async function uninstallWithImpact(page, card, { expectView = false } = {}) {
  const inspect = async () => {
    const response = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/manage/unified/impact"));
    await card.getByRole("button", { name: /^(卸载|Uninstall)$/i }).click();
    const result = await response;
    assert.ok(result.ok());
    return result.json();
  };
  const impact = await inspect();
  if (expectView) assert.ok(impact.views?.length, "A saved workspace must be reported before removal");
  if (!Object.values(impact).some(rows => rows.length)) return;
  const dialog = page.getByRole("alertdialog").filter({ hasText: /受影响的项目|Affected items/i });
  await dialog.waitFor();
  if (expectView) {
    assert.ok((await dialog.innerText()).includes(impact.views[0]));
    await dialog.getByRole("button", { name: /^(取消|Cancel)$/i }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.ok(await card.isVisible());
    assert.deepEqual(await inspect(), impact);
  }
  await dialog.getByRole("button", { name: /^(卸载|Uninstall)$/i }).click();
  await dialog.waitFor({ state: "hidden" });
}
