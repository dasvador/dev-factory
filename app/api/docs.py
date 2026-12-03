"""/docs — renders the docs/integrations manual fetched live from the repo.

Editing the manual is a `git push` to the factory repo; the /docs pages pick it
up within the cache TTL — no factory redeploy or restart. See docs_service.
"""
import html as _html

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response, RedirectResponse

from app.services import docs_service as ds

router = APIRouter(prefix="/manual", tags=["manual"])


def _nav_html(active: str) -> str:
    out = []
    for gi, (group, items) in enumerate(ds.NAV):
        gcls = "nav-group first" if gi == 0 else "nav-group"
        out.append(f'<div class="{gcls}">{_html.escape(group)}</div>')
        for rel, label in items:
            href = "/manual" if rel == "" else f"/manual/{rel}"
            cls = "nav-item active" if rel == active else "nav-item"
            out.append(f'<a class="{cls}" href="{href}">{_html.escape(label)}</a>')
    return "\n".join(out)


def _shell(active: str, content: str, title: str = "연동 매뉴얼") -> str:
    return f"""<!doctype html><html lang="ko"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_html.escape(title)} · dev-factory</title>
<style>
:root{{--bg:#f6f7f9;--surface:#fff;--surface2:#eef2f7;--ink:#1b2230;--muted:#5c6675;
--border:#e2e7ef;--accent:#2563eb;--accent-soft:#e8f0ff;--code:#0b1220;--code-ink:#d6e2f5;
--font:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Malgun Gothic","Apple SD Gothic Neo",sans-serif;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0f1420;--surface:#161d2b;--surface2:#1c2536;
--ink:#e7ecf4;--muted:#9aa5b7;--border:#28324a;--accent:#5b9bff;--accent-soft:#17233d;
--code:#0a0f1a;--code-ink:#cdd9ef;}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font-family:var(--font);line-height:1.65;
display:flex;-webkit-font-smoothing:antialiased;}}
aside{{width:266px;flex:none;background:var(--surface);border-right:1px solid var(--border);
height:100vh;position:sticky;top:0;overflow-y:auto;padding:22px 14px 44px;}}
aside .brand{{font-weight:800;font-size:1.02rem;padding:2px 10px 4px;letter-spacing:-.01em;}}
.nav-group{{font-size:.72rem;text-transform:uppercase;letter-spacing:.1em;color:var(--faint);
font-weight:700;margin:20px 12px 7px;padding-top:15px;border-top:1px solid var(--border);}}
.nav-group.first{{border-top:none;padding-top:6px;margin-top:12px;}}
.nav-item{{display:block;padding:8px 12px;border-radius:9px;color:var(--ink);text-decoration:none;
font-size:.945rem;font-weight:500;line-height:1.35;transition:background .12s,color .12s;}}
.nav-item:hover{{background:var(--surface2);}}
.nav-item.active{{background:var(--accent-soft);color:var(--accent);font-weight:700;
box-shadow:inset 3px 0 0 var(--accent);}}
aside .brand:focus-visible,.nav-item:focus-visible{{outline:2px solid var(--accent);outline-offset:2px;}}
main{{flex:1;min-width:0;display:flex;justify-content:center;padding:34px 28px 90px;}}
article{{max-width:820px;width:100%;}}
article h1{{font-size:1.7rem;letter-spacing:-.02em;margin:.2rem 0 1rem;}}
article h2{{font-size:1.25rem;margin:2rem 0 .6rem;padding-top:.4rem;letter-spacing:-.01em;}}
article h3{{font-size:1.05rem;margin:1.4rem 0 .4rem;}}
article p,article li{{font-size:.96rem;}}
article a{{color:var(--accent);}}
article code{{font-family:var(--mono);font-size:.85em;background:var(--surface2);
border:1px solid var(--border);border-radius:5px;padding:.08em .4em;}}
article pre{{background:var(--code);color:var(--code-ink);border-radius:10px;padding:13px 15px;
overflow-x:auto;}}
article pre code{{background:none;border:none;padding:0;color:inherit;font-size:.83rem;line-height:1.7;}}
article img{{max-width:100%;border:1px solid var(--border);border-radius:10px;margin:12px 0;
box-shadow:0 1px 3px rgba(0,0,0,.06);cursor:zoom-in;transition:box-shadow .15s,transform .15s;}}
article img:hover{{box-shadow:0 4px 16px rgba(37,99,235,.18);border-color:var(--accent);}}
.lb{{position:fixed;inset:0;z-index:1000;display:none;align-items:center;justify-content:center;
background:rgba(9,12,20,.92);cursor:zoom-out;padding:24px;}}
.lb.open{{display:flex;}}
.lb img{{max-width:97vw;max-height:97vh;border-radius:8px;box-shadow:0 12px 48px rgba(0,0,0,.6);cursor:zoom-out;}}
.lb .hint{{position:fixed;top:16px;right:22px;color:rgba(255,255,255,.75);font-size:.85rem;}}
article table{{border-collapse:collapse;width:100%;margin:12px 0;font-size:.9rem;display:block;overflow-x:auto;}}
article th,article td{{border:1px solid var(--border);padding:7px 11px;text-align:left;}}
article th{{background:var(--surface2);}}
article blockquote{{border-left:3px solid var(--accent);background:var(--surface);margin:14px 0;
padding:8px 16px;border-radius:0 10px 10px 0;color:var(--muted);}}
article ul,article ol{{padding-left:1.4rem;}}
article hr{{border:none;border-top:1px solid var(--border);margin:26px 0;}}
.topbar{{display:none;}}
@media(max-width:820px){{body{{flex-direction:column}}aside{{width:100%;height:auto;position:static;
border-right:none;border-bottom:1px solid var(--border);}}main{{padding:22px 16px 70px}}}}
</style></head><body>
<aside><div class="brand">📷 연동 매뉴얼</div>{_nav_html(active)}</aside>
<main><article>{content}</article></main>
<div class="lb" id="lb"><span class="hint">클릭 또는 Esc로 닫기</span><img alt="확대 이미지"></div>
<script>
(function(){{
  var lb=document.getElementById('lb'), lbimg=lb.querySelector('img');
  document.querySelectorAll('article img').forEach(function(img){{
    img.addEventListener('click',function(){{ lbimg.src=this.src; lb.classList.add('open'); }});
  }});
  function closeLb(){{ lb.classList.remove('open'); lbimg.removeAttribute('src'); }}
  lb.addEventListener('click',closeLb);
  document.addEventListener('keydown',function(e){{ if(e.key==='Escape') closeLb(); }});
}})();
</script>
</body></html>"""


def _not_found(active: str = "") -> HTMLResponse:
    body = ('<h1>문서를 찾을 수 없습니다</h1><p>아직 작성되지 않았거나 경로가 올바르지 않습니다. '
            '<a href="/manual">개요로 돌아가기</a></p>')
    return HTMLResponse(_shell(active, body, "찾을 수 없음"), status_code=404)


@router.get("/refresh")
async def refresh():
    """Bust the cache so the very next page load reflects the latest push."""
    ds.bust_cache()
    return RedirectResponse(url="/manual", status_code=303)


@router.get("/raw/{path:path}")
async def raw(path: str):
    data = await ds.get_raw(path)
    if data is None:
        return Response(status_code=404)
    if ds.is_image(path):
        return Response(content=data, media_type=ds.image_mime(path),
                        headers={"Cache-Control": "public, max-age=300"})
    return Response(content=data, media_type="text/plain; charset=utf-8")


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if request.query_params.get("refresh"):
        ds.bust_cache()
    content = await ds.render_page("")
    if content is None:
        return _not_found("")
    return HTMLResponse(_shell("", content, "개요"))


@router.get("/{path:path}", response_class=HTMLResponse)
async def page(path: str, request: Request):
    if request.query_params.get("refresh"):
        ds.bust_cache()
    content = await ds.render_page(path)
    if content is None:
        return _not_found(path)
    return HTMLResponse(_shell(path, content, path))
