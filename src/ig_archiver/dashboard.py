"""Read-only dashboard rendering; all dynamic text is HTML escaped."""

from __future__ import annotations

import html
import sqlite3
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .runtime import RuntimeStatus

JOBS = {"instants": "インスタント", "stories": "ストーリー", "posts": "投稿", "notes": "ノート"}
PHASES = {
    "starting": "起動中・セッション確認待ち", "waiting": "稼働中（待機）",
    "running": "クロール中", "stopped": "停止", "error": "エラーで停止",
    "read_only": "閲覧専用（このプロセスではクロールしません）",
}


def _escape(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def render_status(con: sqlite3.Connection, runtime: RuntimeStatus | None = None) -> str:
    state = runtime.snapshot() if runtime else {
        "phase": "read_only", "error": "", "timezone": "UTC", "jobs": {},
    }
    try:
        tz = ZoneInfo(state["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        # Still render a startup failure caused by an invalid configured timezone.
        tz = ZoneInfo("UTC")
    now = datetime.now(UTC)

    def timestamp(value) -> str:
        if not value:
            return "—"
        return datetime.fromisoformat(value).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    last_runs = {}
    if "runs" in tables:
        last_runs = {row["job"]: row for row in con.execute(
            "SELECT * FROM runs WHERE id IN (SELECT MAX(id) FROM runs GROUP BY job)"
        )}
    cooldown = None
    if "state" in tables:
        row = con.execute("SELECT value FROM state WHERE key='account_cooldown_until'").fetchone()
        if row and datetime.fromisoformat(row[0]) > now:
            cooldown = row[0]

    phase = PHASES[state["phase"]]
    if cooldown and state["phase"] in {"starting", "waiting"}:
        phase = "クールダウン中（全ジョブ停止・自動再開待ち）"
    rows = []
    for name, label in JOBS.items():
        job = state["jobs"].get(name)
        next_run = None
        if not job:
            activity = "ライブ情報なし"
        elif not job["enabled"]:
            activity = "無効"
        elif state["phase"] in {"error", "stopped"}:
            activity = "停止"
        elif job["started_at"]:
            activity = "実行中（開始: " + timestamp(job["started_at"]) + "）"
        else:
            activity = "クールダウン待ち" if cooldown else "待機"
            next_run = job["next_run"]
            if next_run and cooldown:
                next_run = max((next_run, cooldown), key=datetime.fromisoformat)
            if next_run and datetime.fromisoformat(next_run) <= now:
                activity = "順次実行待ち"

        last = last_runs.get(name)
        result = "未実行" if last is None else "成功" if last["success"] else "失敗"
        rows.append(
            "<tr>" + "".join(f"<td>{_escape(value)}</td>" for value in (
                label, activity, timestamp(next_run), result,
                timestamp(last["ended_at"]) if last else "—", last["detail"] if last else "—",
            )) + "</tr>"
        )
    error = f'<p role="alert">{_escape(state["error"])}</p>' if state["error"] else ""
    cooldown_html = f'<p>アカウントのクールダウン期限: {_escape(timestamp(cooldown))}</p>' if cooldown else ""
    return (
        f'<h2>クロール状況</h2><p><strong>{_escape(phase)}</strong></p>'
        + error + cooldown_html
        + '<p>次回予定はジッター・再試行・クールダウンを反映。ジョブは順番に実行されます。</p>'
        + '<table border="1" cellpadding="6"><thead><tr>'
        '<th>ジョブ</th><th>現在の状態</th><th>次回実行予定</th><th>前回結果</th>'
        '<th>前回終了日時</th><th>保存件数 / エラー詳細</th></tr></thead><tbody>'
        + "".join(rows) + '</tbody></table>'
        + f'<p>更新: {_escape(timestamp(now.isoformat()))}（5秒ごとに自動更新）'
        ' <span id="status-refresh-error" role="status"></span></p>'
    )


STATUS_SCRIPT = """const panel = document.getElementById('crawl-status');
let busy = false;
setInterval(async () => {
  if (busy || document.hidden) return;
  busy = true;
  try {
    const response = await fetch('/status', {cache: 'no-store'});
    if (!response.ok) throw new Error('Status unavailable');
    // The same-origin endpoint returns only server-rendered, HTML-escaped text.
    panel.innerHTML = await response.text();
  } catch (_) {
    document.getElementById('status-refresh-error').textContent =
      ' / 更新に失敗しました。表示は前回取得時点の情報です。';
  } finally {
    busy = false;
  }
}, 5000);
""".encode()
