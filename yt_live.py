"""成員個人 YouTube 直播自動錄影（2026-11-29）。

有些頻道（qwer-update：Magenta @마젠타、Chodan @chodan_）的 YT 直播不留回放，要開播當下就錄。
config.json 每個 artist 的 youtube_live_record 列頻道（只錄影、不推頻道通知，跟 youtube_channels 分開）：
  1. 每輪（POLL_SECONDS）抓 https://www.youtube.com/channel/<id>/live：canonical 變成 watch?v=<videoId> 且頁面有
     "isLive":true ＝ 正在播（預定直播只有 isUpcoming，不算）。
  2. 開播 → 背景子行程 yt-dlp --live-from-start 從頭錄 1080p mp4＋info.json 到 YT_LIVE_DIR；開錄、錄完各私訊 admin。
  3. 錄完排進 yt_archive 佇列（folder＝YT_LIVE_DIR，mp4 已在就不重抓）：回放還在 → 抓韓文自動字幕做統整＋中文外掛字幕
     （同官方 YT 存檔）；回放已經沒有 → 私訊「錄好了、沒字幕」，要統整就拿到 Mac 用 video_toolkit 跑 whisper。
會員限定直播錄不了（私訊告知）。容器重開（部署）會中斷錄影：還在播就下一輪自動從頭重錄；已經下播就私訊說中斷，
並一樣排 yt_archive 試抓回放。部署前先看 state.db 的 yt_live 有沒有 status='recording'（有就等下播再部署）。
手動錄一場（例如 bot 沒抓到）：docker exec -d qwer-update python yt_live.py record <videoId>
YT_LIVE_DIR 沒設或 YT_LIVE=0 關閉。
"""
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

KST = timezone(timedelta(hours=9))
MAX_ATTEMPTS = 5      # 同一場錄影最多開幾次（失敗、容器重開都算）
FAIL_ALERT = 12       # 同一頻道連續幾輪查不到直播頁就私訊（≈1 小時）
EXIT_SKIP, EXIT_ENDED = 2, 4
FORMAT = "bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

_running: dict[str, tuple[subprocess.Popen, Path]] = {}  # videoId → (行程, log 檔)
_fails: dict[str, int] = {}  # 頻道 id → 連續查詢失敗次數


def enabled() -> bool:
    return bool(os.environ.get("YT_LIVE_DIR")) and os.environ.get("YT_LIVE", "1") != "0"


def live_dir() -> Path:
    return Path(os.environ["YT_LIVE_DIR"])


def channels() -> list[dict]:
    try:
        cfg = json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [c for a in cfg.get("artists", []) for c in a.get("youtube_live_record", [])]


def init_db(db: sqlite3.Connection) -> None:
    # status：recording 錄影中（或等下一輪重開）、done 錄好、skipped 會員限定、interrupted 中斷時已下播、failed 放棄
    db.execute("CREATE TABLE IF NOT EXISTS yt_live (vid TEXT PRIMARY KEY, channel TEXT, label TEXT, title TEXT, name TEXT, "
               "status TEXT, attempts INTEGER DEFAULT 0, note TEXT, created INTEGER, updated INTEGER)")


def live_now(channel_id: str) -> tuple[str, str] | None:
    """頻道正在直播 → (videoId, 標題)；沒在播 → None。頁面抓不到或格式不對 → 丟例外。"""
    r = requests.get(f"https://www.youtube.com/channel/{channel_id}/live",
                     headers={"User-Agent": UA, "Accept-Language": "ko,en;q=0.8"}, timeout=30)
    r.raise_for_status()
    m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/([^"]+)"', r.text)
    if not m:
        raise RuntimeError("直播頁沒有 canonical（YouTube 改版或被擋）")
    v = re.fullmatch(r"watch\?v=([\w-]{11})", m.group(1))
    if not v or '"isLive":true' not in r.text:
        return None
    t = re.search(r'<meta name="title" content="([^"]*)"', r.text)
    return v.group(1), html.unescape(t.group(1)) if t else ""


def _admin(text: str) -> None:
    from notify import send_admin
    try:
        send_admin(text[:4000])
    except Exception as e:
        logging.warning("YT 直播錄影通知失敗：%s", e)


def _to_archive(db: sqlite3.Connection, vid: str, title: str) -> None:
    """排進 yt_archive：回放還在就抓字幕做統整；沒了 yt_archive 會私訊（見 yt_archive.step）。"""
    import yt_archive
    if not yt_archive.enabled():
        return
    now = int(time.time())
    folder = str(live_dir())
    if db.execute("SELECT 1 FROM yt_archive WHERE uid=?", (f"yt:{vid}",)).fetchone():
        db.execute("UPDATE yt_archive SET status='pending', attempts=0, created=?, updated=0, folder=? WHERE uid=?",
                   (now, folder, f"yt:{vid}"))
    else:
        db.execute("INSERT INTO yt_archive (uid, title, status, created, updated, folder) VALUES (?,?,?,?,?,?)",
                   (f"yt:{vid}", title, "pending", now, 0, folder))


def _start(db: sqlite3.Connection, vid: str, attempts: int) -> None:
    folder = live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    db.execute("UPDATE yt_live SET attempts=?, updated=? WHERE vid=?", (attempts + 1, int(time.time()), vid))
    db.commit()
    log = folder / f".{vid}.live.log"
    with log.open("w") as f:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "record", vid, str(folder)],
                                stdout=f, stderr=subprocess.STDOUT, umask=0)
    _running[vid] = (proc, log)


def step(db: sqlite3.Connection) -> None:
    """每輪呼叫：收錄完的、查各頻道有沒有在播、開播就開背景錄影。"""
    if not enabled():
        return
    now = int(time.time())
    folder = live_dir()
    for vid, (proc, log) in list(_running.items()):
        if proc.poll() is None:
            continue
        del _running[vid]
        out = log.read_text(errors="replace") if log.exists() else ""
        log.unlink(missing_ok=True)
        lines = out.strip().splitlines() or ["(沒有輸出)"]
        tail = lines[-1]
        name = next((ln[5:].strip() for ln in reversed(lines) if ln.startswith("NAME ")), None)
        title, label = db.execute("SELECT title, label FROM yt_live WHERE vid=?", (vid,)).fetchone()
        if proc.returncode == 0:
            db.execute("UPDATE yt_live SET status='done', name=?, note=NULL, updated=? WHERE vid=?", (name, now, vid))
            _to_archive(db, vid, title)
            mp4 = folder / f"{name}.mp4"
            size = f"{mp4.stat().st_size / 2**30:.1f} GB" if mp4.exists() else "?"
            logging.info("YT 直播錄好 %s（%s）", name, size)
            _admin(f"⏺ {label} YT 直播錄好了（{size}）：{title}\nNAS media/{folder.name}/{name}.mp4\n"
                   "接著試抓回放的自動字幕做統整；回放沒了會再私訊。")
        elif proc.returncode == EXIT_SKIP:
            db.execute("UPDATE yt_live SET status='skipped', note=?, updated=? WHERE vid=?", (tail[:300], now, vid))
            _admin(f"🔒 {label} 的 YT 直播錄不了：{title}\n{tail[:300]}\nhttps://www.youtube.com/watch?v={vid}")
        elif proc.returncode == EXIT_ENDED:
            db.execute("UPDATE yt_live SET status='interrupted', note=?, updated=? WHERE vid=?", (tail[:300], now, vid))
            _to_archive(db, vid, title)
            _admin(f"⚠️ {label} YT 直播開錄前就結束了：{title}\n改試抓回放（沒有會再私訊）")
        else:  # 還在播的話下面查到會重開；已下播就算中斷
            logging.warning("YT 直播錄影結束但失敗 %s：%s", title, tail)
            db.execute("UPDATE yt_live SET note=?, updated=? WHERE vid=?", (tail[:300], now, vid))
        db.commit()

    live, checked = set(), set()
    for ch in channels():
        cid = ch["id"]
        try:
            got = live_now(cid)
        except Exception as e:
            _fails[cid] = _fails.get(cid, 0) + 1
            logging.warning("查 YT 直播失敗 %s（連續 %d 次）：%s", ch.get("label", cid), _fails[cid], e)
            if _fails[cid] == FAIL_ALERT:
                _admin(f"⚠️ 連續 {FAIL_ALERT} 輪查不到 YT 直播頁，直播可能漏錄：{ch.get('label', cid)}\n{e}")
            continue
        if _fails.pop(cid, 0) >= FAIL_ALERT:
            _admin(f"✅ YT 直播頁恢復：{ch.get('label', cid)}")
        checked.add(cid)
        if not got:
            continue
        vid, title = got
        live.add(vid)
        if vid in _running:
            continue
        row = db.execute("SELECT status, attempts, note FROM yt_live WHERE vid=?", (vid,)).fetchone()
        if row is None:
            db.execute("INSERT INTO yt_live (vid, channel, label, title, status, created, updated) VALUES (?,?,?,?,?,?,?)",
                       (vid, cid, ch.get("label", cid), title, "recording", now, now))
            logging.info("YT 直播開播，開始錄影 %s：%s", ch.get("label", cid), title)
            _admin(f"🔴 {ch.get('label', cid)} 開 YT 直播了，開始錄影：{title}\nhttps://www.youtube.com/watch?v={vid}")
            _start(db, vid, 0)
        elif row[0] == "recording":
            if row[1] >= MAX_ATTEMPTS:
                db.execute("UPDATE yt_live SET status='failed', updated=? WHERE vid=?", (now, vid))
                db.commit()
                _admin(f"⚠️ YT 直播錄影放棄（開了 {row[1]} 次）：{title}\n{(row[2] or '')[:300]}")
            else:
                logging.info("YT 直播還在播、錄影沒在跑，從頭重錄 %s（第 %d 次）", title, row[1] + 1)
                _start(db, vid, row[1])

    # 錄影中斷（容器重開、行程失敗）而且已經下播：沒辦法再從頭錄
    for vid, cid, title, label in db.execute(
            "SELECT vid, channel, title, label FROM yt_live WHERE status='recording'").fetchall():
        if vid in _running or vid in live or cid not in checked:
            continue
        db.execute("UPDATE yt_live SET status='interrupted', updated=? WHERE vid=?", (now, vid))
        _to_archive(db, vid, title)
        db.commit()
        parts = [p.name for p in folder.glob(f"*{vid}*") if not p.name.startswith(".")]
        _admin(f"⚠️ {label} YT 直播錄影中斷，而且已經下播：{title}\n"
               + (f"NAS media/{folder.name}/ 留有殘檔：{'、'.join(parts[:5])}\n" if parts else "")
               + "改試抓回放（沒有會再私訊）")

    import yt_archive
    yt_archive.step(db)  # 錄好排進去的：抓回放字幕、統整（沒有官方 archive 頻道的實例也要跑）


# ───── 子行程：錄影 ─────

def record(vid: str, folder: Path | None = None) -> str:
    folder = folder or live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    import yt_archive
    url = f"https://www.youtube.com/watch?v={vid}"
    r = subprocess.run(["yt-dlp", "-J", "--no-warnings", "--no-playlist", url], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        err = (r.stderr.strip().splitlines() or ["(沒有輸出)"])[-1]
        if re.search(r"members|join this channel|Private video", err, re.I):
            print(f"會員限定／私人直播：{err}")
            sys.exit(EXIT_SKIP)
        raise SystemExit(f"yt-dlp 讀不到直播資訊：{err}")
    info = json.loads(r.stdout)
    if info.get("live_status") not in ("is_live", "is_upcoming"):
        print(f"已經不是直播中（{info.get('live_status')}）")
        sys.exit(EXIT_ENDED)
    if info.get("availability") in ("subscriber_only", "premium_only", "needs_auth"):
        print(f"{info['availability']}，錄不了")
        sys.exit(EXIT_SKIP)
    ts = info.get("release_timestamp") or info.get("timestamp") or time.time()
    day = datetime.fromtimestamp(ts, KST).strftime("%Y%m%d")
    title = re.sub(r" \d{4}-\d{2}-\d{2} \d{2}:\d{2}$", "", info.get("title", ""))  # yt-dlp 會在直播標題後面加時間
    name = f"{day}_{yt_archive._safe(title, 50)}_{vid}"
    print(f"NAME {name}")
    mp4 = folder / f"{name}.mp4"
    cmd = ["yt-dlp", "--live-from-start", "--wait-for-video", "60", "--no-progress", "--no-warnings", "--no-mtime",
           "--no-playlist", "-P", str(folder), "-o", f"{name}.%(ext)s", "-f", FORMAT, "--merge-output-format", "mp4",
           "--write-info-json", url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=24 * 3600, umask=0)
    if r.returncode != 0 or not mp4.exists():
        raise SystemExit(f"錄影失敗：{(r.stderr.strip().splitlines() or ['?'])[-1]}")
    print(f"錄好：{mp4.name}（{mp4.stat().st_size / 2**20:.0f} MB）")
    print(f"NAME {name}")
    return name


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "record":
        record(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None)
    else:
        sys.exit("用法：python yt_live.py record <videoId> [資料夾]")
