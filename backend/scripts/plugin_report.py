"""Offline reports from the lab's allowlisted measurements. No external assets or scripts."""
from html import escape


def text(value):
    return escape(str(value), quote=True)


def write_report(path, result):
    passed = result["status"] == "passed"
    projects = {p["id"]: p for p in result["projects"]}
    order = result.get("activationOrder") or list(projects)
    calls = result.get("calls", [])
    ran = sum("rows" in item for item in calls)
    title = "Graph verified" if passed else "Graph rehearsal failed"
    maximum = max((item.get("elapsedMs", 0) for item in calls), default=0) or 1
    sections = []
    for name in order:
        item = projects[name]
        runtimes = " + ".join(item["runtimes"])
        sections.append(f'<li><b>{text(name)}</b> · {text(item["version"])} <span>{text(runtimes)}</span>'
                        f'<code>{text(item["digest"])}</code></li>')
    rows = []
    for row in calls:
        elapsed = row.get("elapsedMs", 0)
        width = max(0.0, min(100.0, 100 * elapsed / maximum))
        summary = row.get("skipped") or (str(row["rows"]) + " rows" if "rows" in row else "Failed")
        rows.append(f'<tr><td><b>{text(row["provider"])}</b><br>→ {text(row["consumer"])}</td>'
                    f'<td>{text(row["link"])}<br><span>{text(row["mode"])}</span></td>'
                    f'<td>{text(summary)}<code>{text(row.get("result", ""))}</code></td>'
                    f'<td>{int(elapsed)} ms<div class="bar" style="width:{width:.1f}%"></div></td></tr>')
    state = "All links revoked · No workers or receipts remain" if passed else (
        "Stage " + text(result.get("stage", "worker")) + " · " + text(result.get("error", "Unavailable")))
    color = "#047857" if passed else "#be123c"
    html = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title} | CandleScope</title>
<style>
*{{box-sizing:border-box}}body{{color:#182535;background:#f4f7f9;font:16px/1.55 system-ui;margin:0}}
main{{margin:3rem auto;padding:0 5%;max-width:1100px}}h1{{font-size:clamp(28px,4vw,48px);letter-spacing:-.03em;margin:.5rem 0}}
small{{color:#46586f;letter-spacing:.12em;font-weight:bold}}strong{{color:{color}}}
section{{background:white;border:1px solid #d9e1e8;border-radius:12px;padding:1rem 1.4rem;margin-top:1.5rem;overflow:auto}}
h2{{font-size:19px;margin:.3rem 0 1rem}}table{{border-collapse:collapse;width:100%;font-size:14px;text-align:left}}
td,th,li{{padding:.8rem;border-bottom:1px solid #e6edf2;vertical-align:top}}td{{overflow-wrap:anywhere}}td:last-child{{min-width:110px}}
code{{display:block;color:#587088;font-size:12px;overflow-wrap:anywhere}}span{{color:#516579}}
.bar{{height:6px;background:{color};margin-top:.4rem;border-radius:6px}}footer{{font-size:13px;color:#516579;margin-top:1rem}}
</style><main><small>CANDLESCOPE &nbsp; / &nbsp; OFFLINE AUTHOR LAB</small>
<h1>{title}</h1><strong>{state}</strong>
<p>{len(projects)} packages · {ran} calls completed · {int(result["elapsedMs"])} ms total</p>
<section><h2>Service checks</h2><table><thead><tr><th>Provider → consumer</th><th>Link</th>
<th>Outcome and result digest</th><th>Duration</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>
<section><h2>Package order and file digests</h2><ol>{''.join(sections)}</ol></section>
<footer>Temporary test identities · Restricted workers · Offline transports · Timings include approval and revocation</footer>
</main></html>"""
    with path.open("x", encoding="utf8", newline="\n") as stream:
        stream.write(html)

def page(path, title, description, body):
    """Trusted, static markup only. Call text() on all project-supplied text before interpolation."""
    doc = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{text(title)} · CandleScope</title>
<style>
:root{{color-scheme:light dark;font:16px/1.55 system-ui,sans-serif;color:light-dark(#142633,#e5edf4);
background:light-dark(#f3f5f7,#101924);--accent:light-dark(#00725f,#65d6be)}}
body{{max-width:960px;margin:4vh auto;padding:0 4vw 5vh}} header{{padding:1em 0}}
small,svg{{color:var(--accent)}}small{{font-weight:700;letter-spacing:.14em}}
h1,h2{{line-height:1.2}} h1{{font-size:clamp(2rem,5vw,3.2rem);margin:.25em 0}}
h2{{font-size:1.16rem;margin:.25rem 0 .5rem}}
section{{border:1px solid #859bb54d;padding:1.3em 1.4em;border-radius:12px;margin:1em 0;
background:light-dark(white,#152534);overflow-wrap:anywhere}}
code,span{{font-size:.88rem;opacity:.84}}code{{overflow-wrap:anywhere}} svg{{display:block;width:100%}}
li{{margin:.4em 0}} a{{color:var(--accent)}} nav{{display:flex;flex-wrap:wrap;gap:1em}}
</style>
<main><header><small>CANDLESCOPE / PLUGINS</small><h1>{text(title)}</h1>{text(description)}</header>
{body}</main></html>"""
    with path.open("x", encoding="utf8", newline="\n") as stream:
        stream.write(doc)
