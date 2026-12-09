#!/usr/bin/env python3
"""Generate docs/how-it-works.svg, the "how it works, in four steps" animation in README.md.

Edit STEPS (captions) or STAGES (packet moves and labels) below, then run:

    python3 docs/how-it-works.py

The output is one self-contained SVG animated with CSS only, because GitHub shows
README images with <img>, which runs no JavaScript. Viewers who ask for reduced
motion get the static diagram with all four steps.
"""
import math
import re
import textwrap
from pathlib import Path

OUT = Path(__file__).with_suffix(".svg")

STEPS = [
    "The LLM in its container calls `list_accounts` on the MCP server for initial setup.",
    "It writes a local, fake AWS setup: every profile in `~/.aws` points at the proxy and uses dummy keys.",
    "AWS calls go through the proxy, which re-signs them with real creds. Logs, S3 text and Athena reads come back with PII masked by nonny.",
    "Every other call works the same as direct AWS access. Responses come back unchanged, real data included.",
]

# One list of actions per step, played in order, then 700 ms before the next step.
# ("tag", text, kind): packet label and colour; kind "" (accent), raw, masked, pass, or off (hidden).
# ("move", points, ms): ease-in-out along the points. ("sleep", ms). ("place", x, y). ("hit", ms): pulse nonny.
STAGES = [
    [("place", 225, 105), ("tag", "list_accounts", ""), ("sleep", 400),
     ("move", [(225, 105), (345, 105)], 1100), ("sleep", 300),
     ("tag", "config files", ""), ("move", [(345, 105), (225, 105)], 1100), ("sleep", 500)],
    [("tag", "", "off"), ("sleep", 2600)],
    [("place", 225, 222), ("tag", "FilterLogEvents", ""), ("move", [(225, 222), (345, 222)], 1000),
     ("tag", "", ""), ("move", [(345, 222), (535, 200)], 500),
     ("tag", "re-signed", ""), ("move", [(535, 200), (655, 115)], 900), ("sleep", 300),
     ("tag", "jane@example.com", "raw"), ("move", [(655, 115), (535, 200)], 1000),
     ("tag", "", "raw"), ("move", [(535, 200), (440, 243)], 500), ("hit", 700),
     ("tag", "", "masked"), ("move", [(440, 243), (345, 222)], 400),
     ("tag", "__EMAIL_ADDRESS_1__", "masked"), ("move", [(345, 222), (225, 222)], 1100), ("sleep", 900)],
    [("place", 225, 222), ("tag", "GetItem", ""), ("move", [(225, 222), (345, 222)], 1000),
     ("tag", "", ""), ("move", [(345, 222), (525, 222), (535, 240)], 500),
     ("tag", "re-signed", ""), ("move", [(535, 240), (655, 225)], 800), ("sleep", 300),
     ("tag", "real data", "pass"), ("move", [(655, 225), (535, 240)], 800),
     ("tag", "", "pass"), ("move", [(535, 240), (525, 222), (345, 222)], 500),
     ("tag", "real data, unchanged", "pass"), ("move", [(345, 222), (225, 222)], 1100), ("sleep", 900)],
]
GAP_MS = 700
FRAME_MS = 40  # packet position sample rate

# Which highlight overlays and dimmed parts each step shows: element id -> opacity per step 1..4.
# The static (reduced-motion) view is opacity 0 for overlays and 1 for the rest.
STAGE_OPACITY = {
    "hl-mcp": (1, 0, 0, 0), "hl-file": (0, 1, 0, 0), "hl-proxy": (0, 0, 1, 1),
    "hl-masked": (0, 0, 1, 0), "hl-other": (0, 0, 0, 1),
    "n-file": (.3, 1, 1, 1), "nonny": (.4, .4, 1, .4),
    **{f"step-{i}": tuple(1 if j == i else .45 for j in range(4)) for i in range(4)},
    **{f"step-on-{i}": tuple(1 if j == i else 0 for j in range(4)) for i in range(4)},
}


def ease(t):
    return 2 * t * t if t < .5 else 1 - (-2 * t + 2) ** 2 / 2


def along(pts, f):
    """Point at fraction f of the path through pts, by length."""
    segs = [math.dist(a, b) for a, b in zip(pts, pts[1:])]
    d = f * sum(segs)
    for i, s in enumerate(segs):
        if d <= s or i == len(segs) - 1:
            a, b, k = pts[i], pts[i + 1], min(1, d / s) if s else 1
            return a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k
        d -= s


def timeline():
    """Play STAGES once: packet keyframes [(ms, x, y)] and state changes [(ms, state dict)]."""
    t, pos, frames, states = 0, (225, 105), [], []
    state = {"stage": 0, "tag": ("", "off"), "hit": 0}

    def change(**kw):
        state.update(kw)
        if states and states[-1][0] == t:
            states.pop()  # several changes at one instant: keep the last
        states.append((t, dict(state)))

    for n, actions in enumerate(STAGES):
        change(stage=n)
        for a in actions:
            if a[0] == "place":
                if frames:  # jump: hold the old spot until 1 ms before
                    frames.append((max(frames[-1][0], t - 1), *pos))
                pos = a[1:]
                frames.append((t, *pos))
            elif a[0] == "tag":
                change(tag=a[1:])
            elif a[0] == "sleep":
                frames.append((t, *pos))
                t += a[1]
            elif a[0] == "hit":
                change(hit=1)
                t += a[1]
                change(hit=0)
            elif a[0] == "move":
                pts, ms = a[1], a[2]
                steps = max(1, ms // FRAME_MS)
                frames += [(t + ms * i / steps, *along(pts, ease(i / steps))) for i in range(steps + 1)]
                t += ms
                pos = pts[-1]
        frames.append((t, *pos))
        t += GAP_MS
    frames.append((t, *pos))
    return t, frames, states


def pct(ms, total):
    return f"{100 * ms / total:.3f}".rstrip("0").rstrip(".") + "%"


def step_keyframes(name, values, total):
    """Discrete opacity keyframes: values is [(ms, opacity)], only changes are kept."""
    out, last = [], None
    for ms, v in values:
        if v != last:
            out.append(f"{pct(ms, total)}{{opacity:{v}}}")
            last = v
    out.append(f"100%{{opacity:{last}}}")
    return f"@keyframes {name}{{{''.join(out)}}}"


def caption(text, x, y, width_chars=25, line=17):
    """Wrapped caption lines; `code` spans become monospace tspans."""
    out = []
    for i, ln in enumerate(textwrap.wrap(text, width_chars)):
        parts = re.split(r"(`[^`]*`?)", ln)
        spans = "".join(
            f'<tspan class="code">{esc(p.strip("`"))}</tspan>' if p.startswith("`") else esc(p)
            for p in parts if p)
        out.append(f'<text x="{x}" y="{y + i * line}">{spans}</text>')
    return "\n".join(out)


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build():
    total, frames, states = timeline()
    tags = sorted({s["tag"] for _, s in states if s["tag"][0]}, key=str)
    kinds = ["", "raw", "masked", "pass"]
    css = []

    pkt = "".join(f"{pct(ms, total)}{{transform:translate({x:.1f}px,{y:.1f}px)}}" for ms, x, y in frames)
    css.append(f"@keyframes pkt{{{pkt}}}")
    anim = [("#pkt", "pkt", "linear")]

    def add(sel, name, fn):
        css.append(step_keyframes(name, [(ms, fn(s)) for ms, s in states], total))
        anim.append((sel, name, "step-end"))

    for el, per_stage in STAGE_OPACITY.items():
        add(f"#{el}", el, lambda s, p=per_stage: p[s["stage"]])
    add("#hl-hit", "hit", lambda s: s["hit"])
    for k in kinds:
        add(f"#dot-{k or 'accent'}", f"dot-{k or 'accent'}", lambda s, k=k: int(s["tag"][1] == k))
    for i, tg in enumerate(tags):
        add(f"#tag-{i}", f"tag-{i}", lambda s, tg=tg: int(s["tag"] == tg))
    css += [f"{sel}{{animation:{name} {total}ms {fn} infinite}}" for sel, name, fn in anim]

    labels = "\n".join(
        f'<text id="tag-{i}" class="pkt-label {k}" y="-14">{esc(t)}</text>' for i, (t, k) in enumerate(tags))
    dots = "\n".join(f'<circle id="dot-{k or "accent"}" class="dot {k}" r="7"/>' for k in kinds)

    card_w, card_y, card_h = 203, 322, 162
    cards = []
    for i, text in enumerate(STEPS):
        x = 16 + i * (card_w + 12)
        cards.append(f'''<rect class="card" x="{x}" y="{card_y}" width="{card_w}" height="{card_h}" rx="10"/>
<rect id="step-on-{i}" class="card-on" x="{x}" y="{card_y}" width="{card_w}" height="{card_h}" rx="10"/>
<g id="step-{i}"><circle class="badge" cx="{x + 25}" cy="{card_y + 25}" r="12"/>
<text class="badge-n" x="{x + 25}" y="{card_y + 30}">{i + 1}</text>
<g class="cap">{caption(text, x + 13, card_y + 58)}</g>
</g>''')

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 {card_y + card_h + 16}" role="img" aria-labelledby="t d">
<title id="t">How aws-mcp works, in four steps</title>
<desc id="d">The LLM agent gets config from the MCP server, writes a local AWS config with fake keys, then sends AWS calls to the proxy. The proxy re-signs them with real credentials. Logs, S3 text and Athena responses are masked by nonny; every other call passes through unchanged.</desc>
<!-- Generated by docs/how-it-works.py. Edit that file and run it again; do not edit this one. -->
<style>
svg{{--bg:#f6f7f9;--surface:#fff;--fg:#1b2430;--muted:#5a6677;--line:#dde2ea;--accent:#2f5bd3;--code-bg:#eef1f6;
--ok:#1f7a4a;--ok-bg:#e6f4ec;--warn:#9a6400;--bad:#b3261e;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--sans:-apple-system,"Segoe UI",system-ui,Helvetica,Arial,sans-serif}}
@media (prefers-color-scheme:dark){{svg{{--bg:#11151b;--surface:#181e26;--fg:#e3e8ef;--muted:#98a3b3;--line:#2a323d;
--accent:#7ea2ff;--code-bg:#1f2630;--ok:#6fd39c;--ok-bg:#15281e;--warn:#f2c45a;--bad:#ff8a80}}}}
text{{font:12px var(--mono);fill:var(--muted)}}
.head{{font:600 15px var(--sans);fill:var(--fg)}}
.zlabel{{font-size:11px;letter-spacing:.08em}}
.canvas{{fill:var(--surface);stroke:var(--line)}}
.zone{{fill:none;stroke:var(--line);stroke-width:1.5;stroke-dasharray:6 5}}
.wire{{fill:none;stroke:var(--line);stroke-width:2}}
.box{{fill:var(--bg);stroke:var(--line);stroke-width:1.5}}
.hl{{fill:none;stroke-width:2.5;opacity:0}}
#hl-mcp,#hl-file,#hl-proxy{{stroke:var(--accent)}} #hl-masked{{stroke:var(--ok)}} #hl-other{{stroke:var(--warn)}}
text.ok{{fill:var(--ok)}} text.warn{{fill:var(--warn)}}
#nonny rect{{fill:var(--ok-bg);stroke:var(--ok);stroke-width:1.5}}
#nonny text{{fill:var(--ok);font-weight:500;text-anchor:middle}}
#hl-hit{{fill:none;stroke:var(--ok);stroke-width:4;opacity:0}}
.dot,.pkt-label{{opacity:0}}
.dot{{fill:var(--accent);stroke:var(--surface);stroke-width:2.5}}
.dot.raw{{fill:var(--bad)}} .dot.masked{{fill:var(--ok)}} .dot.pass{{fill:var(--warn)}}
.pkt-label{{font-size:12.5px;font-weight:500;fill:var(--accent);text-anchor:middle;paint-order:stroke;stroke:var(--surface);stroke-width:5px;stroke-linejoin:round}}
.pkt-label.raw{{fill:var(--bad)}} .pkt-label.masked{{fill:var(--ok)}} .pkt-label.pass{{fill:var(--warn)}}
.card{{fill:var(--surface);stroke:var(--line)}}
.card-on{{fill:none;stroke:var(--accent);stroke-width:1.5;opacity:0}}
.badge{{fill:var(--code-bg)}}
.badge-n{{font-weight:600;font-size:13px;fill:var(--accent);text-anchor:middle}}
.cap text{{font:13px var(--sans);fill:var(--fg)}}
.cap .code{{font-family:var(--mono);font-size:12px}}
@media (prefers-reduced-motion:no-preference){{
{chr(10).join(css)}
}}
</style>
<rect class="canvas" x=".5" y=".5" width="879" height="310" rx="12"/>
<rect class="zone" x="16" y="16" width="238" height="276" rx="12"/>
<text class="zlabel" x="30" y="38">AGENT CONTAINER</text>
<text x="30" y="282">internal network, no internet</text>
<rect class="zone" x="316" y="16" width="248" height="276" rx="12"/>
<text class="zlabel" x="330" y="38">AWS-MCP CONTAINER</text>
<text x="330" y="282">real creds: /awscreds (ro)</text>
<rect class="zone" x="626" y="16" width="238" height="276" rx="12"/>
<text class="zlabel" x="640" y="38">AWS</text>
<text x="640" y="282">one profile per account</text>
<g transform="translate(0 -8)">
<path class="wire" d="M225 105 H345 M135 135 V170 M225 222 H345 M535 200 L655 115 M535 240 L655 225"/>
<rect class="box" x="45" y="75" width="180" height="60" rx="8"/><text class="head" x="60" y="100">LLM agent</text><text x="60" y="120">aws CLI / boto3</text>
<g id="n-file"><rect class="box" x="45" y="170" width="180" height="100" rx="8"/><text class="head" x="60" y="193">~/.aws/config</text><text x="60" y="214">endpoint = proxy:8080</text><text x="60" y="233">key = acme-prod</text><text class="warn" x="60" y="252">secret = unused</text></g>
<rect id="hl-file" class="hl" x="45" y="170" width="180" height="100" rx="8"/>
<rect class="box" x="345" y="75" width="190" height="60" rx="8"/><text class="head" x="360" y="100">MCP :8000</text><text x="360" y="120">list_accounts tool</text>
<rect id="hl-mcp" class="hl" x="345" y="75" width="190" height="60" rx="8"/>
<rect class="box" x="345" y="170" width="190" height="100" rx="8"/><text class="head" x="360" y="193">proxy :8080</text><text x="360" y="212">re-signs, real creds</text>
<rect id="hl-proxy" class="hl" x="345" y="170" width="190" height="100" rx="8"/>
<g id="nonny"><rect x="360" y="229" width="160" height="28" rx="14"/><text x="440" y="247">nonny: mask PII</text></g>
<rect id="hl-hit" x="360" y="229" width="160" height="28" rx="14"/>
<rect class="box" x="655" y="75" width="190" height="80" rx="8"/><text class="head" x="670" y="100">Logs, S3, Athena</text><text x="670" y="120">data reads</text><text class="ok" x="670" y="139">masked by nonny</text>
<rect id="hl-masked" class="hl" x="655" y="75" width="190" height="80" rx="8"/>
<rect class="box" x="655" y="185" width="190" height="80" rx="8"/><text class="head" x="670" y="210">Every other call</text><text x="670" y="230">DynamoDB, SQS, EC2, …</text><text class="warn" x="670" y="249">unchanged, real data</text>
<rect id="hl-other" class="hl" x="655" y="185" width="190" height="80" rx="8"/>
<g id="pkt">
{dots}
{labels}
</g>
</g>
{chr(10).join(cards)}
</svg>
'''


if __name__ == "__main__":
    total, frames, _ = timeline()
    assert all(a[0] <= b[0] for a, b in zip(frames, frames[1:])), "packet keyframes out of order"
    assert frames[-1][0] == total
    OUT.write_text(build())
    print(f"wrote {OUT} ({total / 1000:.1f} s loop)")
