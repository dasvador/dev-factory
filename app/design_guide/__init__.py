"""디자이너 가이드(md) 기반 디자인 생성.

``app.design_forge``(Google Stitch MCP)와 **의도적으로 분리된 패키지**다.
``app.design_forge.__init__``은 ``mcp_client``를 통해 파이썬 ``mcp`` 패키지를
모듈 레벨에서 import하므로, 이 엔진을 그 패키지 안에 두면 ``mcp``(Python 3.10+)와
gcloud 세팅에 다시 묶인다 — 과거 alpha에서 디자인 생성이 통째로 죽었던 원인이다.
여기 두면 Claude CLI와 로컬 md 파일만 있으면 동작한다.
"""

from app.design_guide.engine import GuideDesignError, generate_design_from_guide

__all__ = ["generate_design_from_guide", "GuideDesignError"]
