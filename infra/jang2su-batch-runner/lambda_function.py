"""jang2su-batch-runner — EventBridge Scheduler가 호출하는 얇은 prod 배치 실행 Lambda.

prod 자율 스케줄 실행 전용(팩토리 독립 = 컴플라이언스). 흐름:

  EventBridge Scheduler(cron) --Input(JSON)--> 이 Lambda
    1) POST {prod_url}/api/cron/{job}              (Bearer CRON_SECRET) : 실제 잡 실행
    2) POST {factory_base}/api/project-settings/{project_id}/batch/{job}/report?env=prod
                                                  (Bearer CRON_SECRET) : 결과를 중앙 이력(ps_batch_runs)에 기록

VPC(webhook-redirect 인프라 재사용)에서 실행 →
  - prod 앱: 공개({name}.apps.jan2s.ai), NAT egress로 도달
  - 팩토리: 사설 10.0.130.22:8888, 동일 VPC 사설 라우팅으로 도달
urllib3는 Lambda python 런타임에 기본 포함(레이어 불필요).

Input(JSON) 필드:
  factory_base : 팩토리 base URL (예: http://10.0.130.22:8888)
  project_id   : 프로젝트 id
  job          : 잡 이름
  prod_url     : prod 앱 base (예: https://{name}.apps.jan2s.ai)
  cron_secret  : 프로젝트×prod CRON_SECRET (양 호출의 Bearer 토큰 — 동일 시크릿)
  dry_run      : (opt) 기본 False
  batch_size   : (opt) 1회 처리 건수
"""
import json
import time
from datetime import datetime, timezone, timedelta

import urllib3

_KST = timezone(timedelta(hours=9))
_http = urllib3.PoolManager()
_RUN_TIMEOUT = 50.0      # prod 잡 1회(유계 배치). Lambda timeout은 이보다 커야 함(>=60s)
_REPORT_TIMEOUT = 10.0


def _iso(dt):
    return dt.replace(microsecond=0).isoformat()


def _post(url, secret, body, timeout):
    r = _http.request(
        "POST", url,
        headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"},
        body=json.dumps(body).encode("utf-8"),
        timeout=urllib3.Timeout(total=timeout),
        retries=False,
    )
    try:
        parsed = json.loads(r.data.decode("utf-8"))
    except Exception:
        parsed = r.data.decode("utf-8", "replace")
    return r.status, parsed


def lambda_handler(event, context):
    # EventBridge Scheduler는 target Input(JSON)을 event로 그대로 전달한다.
    factory_base = str(event["factory_base"]).rstrip("/")
    project_id = event["project_id"]
    job = event["job"]
    prod_url = str(event["prod_url"]).rstrip("/")
    secret = event["cron_secret"]
    dry_run = bool(event.get("dry_run", False))
    batch_size = event.get("batch_size")

    # 1) 실제 잡 실행 (prod 앱)
    started = datetime.now(_KST)
    t0 = time.monotonic()
    http_status, result, error = 0, None, None
    try:
        payload = {"job": job, "dry_run": dry_run}
        if batch_size is not None:
            payload["batch_size"] = batch_size
        http_status, body = _post(prod_url + "/api/cron/" + job, secret, payload, _RUN_TIMEOUT)
        result = body if isinstance(body, dict) else {"raw": body}
    except Exception as e:  # 호출 실패도 fail로 기록되도록 보고 단계로 진행
        error = "prod 호출 실패: " + repr(e)
    duration_ms = int((time.monotonic() - t0) * 1000)
    finished = datetime.now(_KST)

    # 2) 결과 보고 (팩토리 → ps_batch_runs)
    report = {
        "trigger": "schedule",
        "dry_run": dry_run,
        "http_status": http_status,
        "result": result,
        "error": error,
        "started_at": _iso(started),
        "finished_at": _iso(finished),
        "duration_ms": duration_ms,
    }
    report_url = "%s/api/project-settings/%s/batch/%s/report?env=prod" % (factory_base, project_id, job)
    try:
        report_status, _ = _post(report_url, secret, report, _REPORT_TIMEOUT)
    except Exception as e:
        # 잡은 돌았으나 보고 실패 — CloudWatch 로그로 남긴다(이력엔 안 남음)
        print("[batch-runner] report 실패:", repr(e), "job_http=", http_status)
        return {"ok": False, "stage": "report", "error": repr(e), "job_http": http_status}

    return {
        "ok": http_status == 200,
        "job_http": http_status,
        "report_http": report_status,
        "duration_ms": duration_ms,
    }
