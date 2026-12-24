# -*- coding: utf-8 -*-
"""
领克App 每日任务编排入口（签到 + 分享 + 积分查询 + 结果通知）。

- run_daily_tasks()：编排"查积分 -> 签到 -> 分享 -> 再查积分对比"，返回结构化结果字典。
- run_and_notify()：加载 token -> 执行每日任务 -> 组装 Markdown -> 推送到 Bark。

签到/分享成功后 myEnergy 接口的积分有几秒异步延迟，故查询"之后积分"前会先 sleep。

用法:
    python3 lynkco_daily_tasks.py    # 执行每日任务（签到+分享）并推送结果
"""
import json
import os
import sys
import time

from lynkco_common import env_value, mask_sensitive
from lynkco_login import load_token
from lynkco_notify import build_markdown_report, send_notifications
from lynkco_sign import LynkCoSignClient
from lynkco_share import LynkCoShareClient

# 签到/分享完成后，等待多久再查询"之后积分"，单位秒。经真机验证 3~5 秒足够
# 让服务端把能量体变化同步到 myEnergy 接口，可通过环境变量覆盖。
ENERGY_REFRESH_DELAY_SECONDS = float(env_value("LYNKCO_ENERGY_DELAY", "5"))

EP_MY_ENERGY = "/app/energy/myEnergy"


def get_my_energy(client: LynkCoSignClient) -> dict:
    """查询当前账号的能量体积分（GET /app/energy/myEnergy，与签到共用同一网关/签名体系）。"""
    resp = client._request("GET", EP_MY_ENERGY)
    return resp.json()


def run_daily_tasks(token: str, do_share: bool = True,
                    skip_share_if_already_signed: bool = False) -> dict:
    """
    编排执行一次完整的"签到 + 分享"流程，返回汇总结果字典：
    {"energy_before", "day_info", "already_signed", "sign_result", "continue_info",
     "growth_before", "tasks_before", "share_result", "energy_after",
     "growth_after", "tasks_after"}（已签到/do_share=False 时对应字段为 None）。

    do_share 默认 True，供需要在测试/脚本中跳过分享的调用方使用；
    云端签到传入 do_share=False，跳过分享。
    """
    result = {}

    sign_client = LynkCoSignClient(token)

    result["energy_before"] = get_my_energy(sign_client)

    day_info = sign_client.get_sign_day_info()
    result["day_info"] = day_info

    status = (day_info.get("data") or {}).get("signStatus")
    if not day_info.get("success") or status not in (0, 1, "0", "1"):
        raise RuntimeError("未能确认今日签到状态，已停止")
    already_signed = int(status) == 1
    result["already_signed"] = already_signed

    if already_signed:
        result["sign_result"] = None
    else:
        result["sign_result"] = sign_client.do_sign()

    result["continue_info"] = sign_client.get_continue_days()
    result["growth_before"] = sign_client.get_growth()
    result["tasks_before"] = sign_client.get_task_list()

    should_share = do_share and not (already_signed and skip_share_if_already_signed)
    if should_share:
        share_client = LynkCoShareClient(token)
        try:
            result["share_result"] = share_client.do_share()
        except Exception as e:
            result["share_result"] = {"ok": False, "detail": {"message": f"分享任务异常: {e}"}}
    else:
        result["share_result"] = None

    # 积分变化有异步延迟，等待片刻再查询，避免看到"没有变化"的假象。
    if not already_signed or (should_share and (result.get("share_result") or {}).get("ok")):
        time.sleep(ENERGY_REFRESH_DELAY_SECONDS)
    result["energy_after"] = get_my_energy(sign_client)
    result["growth_after"] = sign_client.get_growth()
    result["tasks_after"] = sign_client.get_task_list()

    return result


def _github_run_url():
    server = env_value("GITHUB_SERVER_URL")
    repo = env_value("GITHUB_REPOSITORY")
    run_id = env_value("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def _send_failure_alert(err: Exception) -> None:
    """在 token 续期失败或签到异常时发送告警推送，推送本身失败不影响主异常抛出。"""
    icon = env_value("LYNKCO_BARK_ICON") or None
    open_url = _github_run_url()
    err_text = str(err).strip() or err.__class__.__name__
    if len(err_text) > 300:
        err_text = err_text[:300] + "..."
    markdown_body = (
        "### ❌ 每日签到执行失败\n"
        f"- 错误类型：`{err.__class__.__name__}`\n"
        f"- 原因摘要：{err_text}\n"
        "- 排查建议：若距上次登录已接近 30 天，请更新 `LYNKCO_REFRESH_TOKEN`。"
    )
    try:
        send_notifications(
            title="⚠️ 领克App · 自动签到失败",
            markdown_body=markdown_body,
            icon=icon,
            open_url=open_url,
        )
    except Exception as notify_err:
        print(f"[警告] 失败告警推送失败: {notify_err}")


def run_and_notify(do_share: bool = True,
                   skip_if_already_signed: bool = False) -> dict:
    """
    完整入口：加载 token -> 执行每日任务(run_daily_tasks) -> 组装 Markdown
    -> 推送到已配置的通知渠道（Bark、飞书、钉钉、企业微信）。

    默认执行签到和分享，可传入 do_share=False 关闭分享。
    当 skip_if_already_signed=True 且今日已签到时，跳过重复分享与重复推送
    （用于双时间点兜底定时任务，避免同一天重复打扰）。
    若 token 续期或任务执行抛异常，会尝试发送失败告警后再向上抛出。

    返回值同 run_daily_tasks()，并额外附带 "notify_result" 字段（Bark
    推送接口的响应，或 {"skipped": True}）。
    """
    try:
        token = load_token()

        print("=== 执行每日任务 ===")
        result = run_daily_tasks(
            token,
            do_share=do_share,
            skip_share_if_already_signed=skip_if_already_signed,
        )
    except Exception as e:
        _send_failure_alert(e)
        raise

    print(json.dumps(mask_sensitive(result), ensure_ascii=False, indent=2))

    if skip_if_already_signed and result.get("already_signed"):
        print("[信息] 今日已签到，兜底定时跳过重复推送。")
        result["notify_result"] = {"skipped": True, "reason": "already_signed"}
        return result

    markdown_body = build_markdown_report(result)
    print("\n=== 推送内容预览 ===")
    print(markdown_body)

    icon = env_value("LYNKCO_BARK_ICON") or None
    open_url = _github_run_url()
    try:
        notify_result = send_notifications(
            title="领克App · 每日任务",
            markdown_body=markdown_body,
            icon=icon,
            open_url=open_url,
        )
    except Exception as e:
        # 推送失败（网络问题/代理超时等）不应影响签到/分享本身已经成功执行
        # 这一事实，只记录警告，不让整个流程以异常状态退出。
        print(f"[警告] 通知推送失败（不影响签到/分享结果）: {e}")
        notify_result = {"skipped": True, "error": str(e)}
    print("\n=== 通知推送结果 ===")
    print(json.dumps(mask_sensitive(notify_result), ensure_ascii=False, indent=2))

    result["notify_result"] = notify_result
    return result


def main():
    try:
        run_and_notify()
    except RuntimeError as e:
        print(f"[错误] {e}")
        sys.exit(1)
    except Exception as e:
        print(f"[错误] 执行失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
