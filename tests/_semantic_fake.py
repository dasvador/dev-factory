"""Deterministic synonym-aware fake embedder for the semantic search tests (also used by a
child process in the cross-process test)."""
import hashlib
import math
import re

GROUPS = [
    {"로그인", "인증", "auth", "login", "세션", "session"},
    {"시간대", "timezone", "kst", "utc", "날짜"},
    {"결제", "payment", "환불", "refund"},
    {"스크롤", "scroll", "모바일", "mobile", "반응형"},
]


def fake_embed(texts):
    out = []
    for t in texts:
        v = [0.0] * 16
        for w in re.findall(r"[a-z0-9가-힣]+", t.lower()):
            for gi, g in enumerate(GROUPS):
                if any(w.startswith(x) for x in g):
                    v[gi] += 1.0
                    break
            else:
                v[4 + int(hashlib.md5(w.encode()).hexdigest(), 16) % 12] += 0.2
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out
