"""追星機器人：輪詢來源（YouTube／Weverse 成員貼文＋官方公告／IG）→ 翻譯 → 推 Telegram → 同步 Threads。

用法：
  python main.py            # 常駐輪詢
  python main.py --once     # 跑一輪就結束
  python main.py --dry-run  # 不推 TG、不寫 DB，只印出會推什麼
"""
import argparse
import json
import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import notify_threads
import ig_publish
import review
import bot_watchdog
import choice
import live_archive
import live_summary
import yt_archive
import yt_live
from sources import instagram, weverse, youtube

ROOT = Path(__file__).parent
DB_PATH = Path(os.environ.get("DB_PATH", ROOT / "data" / "state.db"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def open_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("CREATE TABLE IF NOT EXISTS seen (uid TEXT PRIMARY KEY, source TEXT, title TEXT, zh_title TEXT, ts INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS sources (source TEXT PRIMARY KEY, initialized INTEGER)")
    # 推過的 Weverse 貼文 → TG message_id，成員留言回覆掛在它下面
    db.execute("CREATE TABLE IF NOT EXISTS tg_messages (uid TEXT PRIMARY KEY, message_id INTEGER)")
    # Threads：TG 推成功後排進佇列，失敗不影響 TG，下輪重試
    db.execute("CREATE TABLE IF NOT EXISTS threads_queue (uid TEXT PRIMARY KEY, payload TEXT, reply_to_uid TEXT, attempts INTEGER, created INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS threads_posted (uid TEXT PRIMARY KEY, media_id TEXT)")
    # 留言 uid → 推播時那一則的第一個 uid（合併推播時 Threads 只記第一個），之後有人回這則留言就接在它底下
    db.execute("CREATE TABLE IF NOT EXISTS comment_heads (uid TEXT PRIMARY KEY, head TEXT)")
    # 翻譯失敗次數；到上限就放棄那則（記 seen、不推）
    db.execute("CREATE TABLE IF NOT EXISTS translate_fail (uid TEXT PRIMARY KEY, attempts INTEGER)")
    # 成員留言彙整：留言翻好先存這裡，同一篇最後一則之後安靜 COMMENT_DIGEST_HOURS，TG／Threads 各發一則（flush_comment_digest）
    db.execute("CREATE TABLE IF NOT EXISTS comment_digest (uid TEXT PRIMARY KEY, post_uid TEXT, data TEXT, created INTEGER)")
    live_archive.init_db(db)
    live_summary.init_db(db)
    yt_archive.init_db(db)
    yt_live.init_db(db)  # 成員個人 YT 直播錄影
    ig_publish.init_db(db)  # IG Reels 排程發佈
    review.init_db(db)  # Threads 發文前審核
    choice.init_db(db)  # 翻不出來時私訊挑譯法
    return db


THREADS_MAX_ATTEMPTS = 5
SEQ_RESERVE = 8  # Threads 留言編號「💬N\n」預留的字數


def _comment_seq(db: sqlite3.Connection, root: str) -> int:
    """這篇貼文底下下一則留言的編號（發成功才寫回 kv，失敗重試號碼不變、被略過不跳號）。"""
    row = db.execute("SELECT v FROM kv WHERE k=?", (f"th_seq:{root}",)).fetchone()
    return int(row[0]) + 1 if row else 1


_PLATFORM = {"yt": "youtube", "wvp": "weverse", "wvn": "weverse", "wvl": "weverse", "ig": "instagram"}


def review_media(post: dict) -> list[dict]:
    """審核預覽要附的照片／影片（照原順序）。Weverse 影片這時才要播放網址（有期限）；要不到就用縮圖。"""
    out = []
    for m in post.get("media") or [{"type": "photo", "url": u} for u in post.get("photos") or []]:
        if m.get("url"):
            out.append({"type": m["type"], "media": m["url"]})
        elif m.get("video_id"):
            try:
                out.append({"type": "video", "media": weverse.video_url(m["video_id"])})
            except Exception as e:
                logging.warning("拿不到 Weverse 影片 %s：%s", m["video_id"], e)
                if m.get("thumb"):
                    out.append({"type": "photo", "media": m["thumb"]})
    return out


def enqueue_threads(db: sqlite3.Connection, uid: str, text: str, images: list[str] | None = None,
                    reply_to_uid: str | None = None, root: str | None = None) -> None:
    """root：成員留言所屬的 Weverse 貼文 uid，發 Threads 時依它編號（💬1、💬2…）。"""
    if not notify_threads.enabled():
        return
    payload = {"text": text, "images": images or []}
    if root:
        payload["root"] = root
    payload = json.dumps(payload, ensure_ascii=False)
    db.execute("INSERT OR IGNORE INTO threads_queue VALUES (?,?,?,0,?)", (uid, payload, reply_to_uid, int(time.time())))


def flush_threads(db: sqlite3.Connection) -> None:
    if not notify_threads.enabled():
        return
    uids = [r[0] for r in db.execute("SELECT uid FROM threads_queue ORDER BY created").fetchall()]
    for uid in uids:
        # 每則現讀：這輪中途可能被刪或換掉（改寫／只發評論換掉了續段，新續段沿用 #2、#3 的 uid）
        row = db.execute("SELECT payload, reply_to_uid, attempts FROM threads_queue WHERE uid=?", (uid,)).fetchone()
        if not row:
            continue
        payload, reply_to_uid, attempts = row
        reply_media = None
        new_parts = None
        p = json.loads(payload)
        if reply_to_uid:
            if db.execute("SELECT 1 FROM threads_queue WHERE uid=?", (reply_to_uid,)).fetchone():
                continue  # 原貼文還沒發出去（或還在審核），等它
            if review.decision(db, reply_to_uid)[0] == "skipped":
                db.execute("DELETE FROM threads_queue WHERE uid=?", (uid,))  # 原貼文被略過，留言／續段也不發
                db.commit()
                continue
            row = db.execute("SELECT media_id FROM threads_posted WHERE uid=?", (reply_to_uid,)).fetchone()
            reply_media = row[0] if row else None
            if not reply_media and reply_to_uid.startswith("wvc:"):
                # 要接的留言沒發上 Threads（原貼文被略過等）→ 這則沒引用原句、單獨發看不懂，不發
                logging.info("Threads 略過 %s（被回覆的留言沒發過 Threads）", uid)
                db.execute("DELETE FROM threads_queue WHERE uid=?", (uid,))
                db.commit()
                continue
        else:
            status, comment = review.decision(db, uid)
            if status in review.PENDING:
                continue  # 等使用者在 TG 按鈕
            if status == "skipped":
                db.execute("DELETE FROM threads_queue WHERE uid=?", (uid,))
                db.commit()
                continue
            # 套用審核結果：評論（放最前面）、改寫全文、去標題／只發評論／拿掉分隔線
            p["text"], new_parts = review.final(db, uid, p["text"])
            if new_parts is not None:  # 續段換掉：先刪舊的，發成功再排新的
                db.execute("DELETE FROM threads_queue WHERE uid LIKE ?", (f"{uid}#%",))
                db.commit()
        seq = _comment_seq(db, p["root"]) if p.get("root") else None
        if seq:  # 成員留言依實際發出順序編號，方便在 Threads 上照順序讀（使用者 2026-11-11 決定）
            p["text"] = f"💬{seq}\n{p['text']}"[: notify_threads.TEXT_LIMIT]
        try:
            media_id = notify_threads.publish(p["text"], p["images"], reply_media)
        except Exception as e:
            attempts += 1
            if attempts >= THREADS_MAX_ATTEMPTS:
                logging.warning("Threads 發文放棄 %s（%d 次失敗）：%s", uid, attempts, notify_threads._mask(e))
                db.execute("DELETE FROM threads_queue WHERE uid=?", (uid,))
            else:
                logging.warning("Threads 發文失敗 %s，下輪重試：%s", uid, notify_threads._mask(e))
                db.execute("UPDATE threads_queue SET attempts=? WHERE uid=?", (attempts, uid))
            db.commit()
            continue
        logging.info("Threads 已發 %s → %s", uid, media_id)
        db.execute("INSERT OR REPLACE INTO threads_posted VALUES (?,?)", (uid, media_id))
        db.execute("DELETE FROM threads_queue WHERE uid=?", (uid,))
        if seq:
            db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (f"th_seq:{p['root']}", str(seq)))
        prev = uid
        for i, part in enumerate(new_parts or [], start=2):  # 改寫後的續段，下一輪接在回覆
            db.execute("INSERT OR IGNORE INTO threads_queue VALUES (?,?,?,0,?)", (f"{uid}#{i}", json.dumps(
                {"text": part, "images": []}, ensure_ascii=False), prev, int(time.time())))
            prev = f"{uid}#{i}"
        db.commit()
        review.mark_posted(db, uid, media_id)


COMMENT_DIGEST_HOURS = float(os.environ.get("COMMENT_DIGEST_HOURS", "0.75"))  # 同一篇最後一則成員留言之後安靜多久發彙整
TG_TEXT_LIMIT = 4000  # TG 單則 4096 字，留點空間給 HTML escape


def _mentions_nick(body: str, nickname: str) -> bool:
    """成員回覆有提到粉絲暱稱（「닉네임」「닉」或直接寫出暱稱）→ 彙整時附上暱稱，不然看不懂。"""
    return "닉" in body or (len(nickname) >= 2 and nickname in body)


def flush_comment_digest(db: sqlite3.Connection) -> None:
    """成員留言彙整（使用者 2026-11-26 決定：成員自己留言、回成員、回粉絲都統一一則）：
    同一篇貼文最後一則成員留言之後安靜 COMMENT_DIGEST_HOURS，「留言」「回粉絲」各一則：TG 掛在原貼文推播底下，Threads 發成原貼文的回覆。
    超過字數上限才切成多則（TG 4000、Threads 500，第 2 則起接在前一則底下）。"""
    from notify import format_comment_digest, send_weverse_comment
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    emoji = {k: v for a in config.get("artists", []) for k, v in (a.get("member_emoji") or {}).items()}
    cutoff = time.time() - COMMENT_DIGEST_HOURS * 3600
    posts = db.execute("SELECT post_uid FROM comment_digest GROUP BY post_uid HAVING MAX(created) <= ?", (cutoff,)).fetchall()
    for (post_uid,) in posts:
        rows = db.execute("SELECT uid, data FROM comment_digest WHERE post_uid=? ORDER BY created, uid", (post_uid,)).fetchall()
        items = [json.loads(r[1]) for r in rows]
        row = db.execute("SELECT message_id FROM tg_messages WHERE uid=?", (post_uid,)).fetchone()
        tg_ids: dict[str, int] = {}
        try:
            for sec in format_comment_digest(items, TG_TEXT_LIMIT, emoji):  # 留言、回粉絲各一則，都掛在原貼文推播底下
                prev = row[0] if row else None
                for part in sec["parts"]:
                    prev = send_weverse_comment(part, prev)
                    for uid in sec["uids"]:
                        tg_ids.setdefault(uid, prev)
        except Exception as e:
            logging.warning("留言彙整推播失敗，下輪重試 %s：%s", post_uid, e)
            continue
        if not items[0].get("membership_only"):  # 會員限定貼文沒發 Threads，底下留言也不發
            # uid 用 wvc: 開頭：前一則沒發上 Threads 時 flush_threads 會連後面的一起略過，不會變成單獨一篇
            for sec in format_comment_digest(items, notify_threads.TEXT_LIMIT - SEQ_RESERVE, emoji):
                base, prev_uid = f"wvc:digest:{post_uid}:{sec['key']}:{sec['uids'][0]}", post_uid
                for i, part in enumerate(sec["parts"], start=1):
                    uid = base if i == 1 else f"{base}#{i}"
                    enqueue_threads(db, uid, part, reply_to_uid=prev_uid, root=post_uid if i == 1 else None)
                    prev_uid = uid
        for uid, _ in rows:
            db.execute("INSERT OR REPLACE INTO tg_messages VALUES (?,?)", (uid, tg_ids.get(uid)))
        db.execute("DELETE FROM comment_digest WHERE post_uid=?", (post_uid,))
        db.commit()
        logging.info("留言彙整 %s：%d 則留言", post_uid, len(items))


COMMENT_WINDOW_DAYS = 7
_ig_last_poll = 0.0  # IG 輪詢比其他來源慢（IG_POLL_SECONDS），避免吃光 Meta 的限流額度
_comments_last_poll: dict[str, float] = {}  # 成員留言每 COMMENT_POLL_SECONDS 抓一次（預設 15 分），成員連回的幾句才合得成一則


def bot_name() -> str:
    return os.environ.get("BOT_NAME", "fanbot")  # 私訊警示的開頭


class TranslateAlert:
    """翻譯失敗時暫停推播（不記 seen，下輪重試），並私訊使用者：開始失敗發一次；之後整輪都沒失敗才發恢復。"""

    def __init__(self) -> None:
        self.failing = False      # 目前處於失敗狀態（已私訊過）
        self.round_failed = False  # 這一輪有沒有翻譯失敗
        self.round_ok = False      # 這一輪有沒有翻譯成功（沒東西可翻不算恢復）
        self.dry_run = False

    def start_round(self, dry_run: bool = False) -> None:
        self.round_failed = self.round_ok = False
        self.dry_run = dry_run

    def fail(self, db: sqlite3.Connection, source: str, item: dict, err: Exception) -> None:
        """記一次失敗；到 TRANSLATE_MAX_ATTEMPTS 次就放棄（記 seen、不推）並私訊。
        翻不出來（NeedsChoice）不算失敗：私訊候選讓使用者挑，一直等到挑好。
        訂閱額度用完也不計次數：一直等到額度重置。"""
        from translate import NeedsChoice
        uid = item["uid"]
        if isinstance(err, NeedsChoice):
            if not self.dry_run:
                choice.ask(db, err, item)
            logging.info("%s 等挑譯法，暫不推播：%r", uid, err.src[:80])
            return
        self.round_failed = True
        if self.dry_run:
            logging.warning("翻譯失敗 %s：%s", uid, err)
            return
        max_attempts = int(os.environ.get("TRANSLATE_MAX_ATTEMPTS", "12"))
        row = db.execute("SELECT attempts FROM translate_fail WHERE uid=?", (uid,)).fetchone()
        quota = live_summary.quota_reset(str(err)) is not None
        attempts = (row[0] if row else 0) + (0 if quota else 1)
        if not quota and attempts >= max_attempts:
            logging.warning("翻譯失敗 %d 次，放棄 %s：%s", attempts, uid, err)
            db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?)",
                       (uid, source, item.get("title", "")[:80], None, int(time.time())))
            db.execute("DELETE FROM translate_fail WHERE uid=?", (uid,))
            db.commit()
            self._send(f"❌ {bot_name()} 翻譯失敗 {attempts} 次，放棄這則（不推播）：\n{item.get('url', uid)}")
            return
        db.execute("INSERT OR REPLACE INTO translate_fail VALUES (?,?)", (uid, attempts))
        db.commit()
        logging.warning("翻譯失敗（%s），%s 暫不推播、下輪重試：%s", "額度用完，不計次數" if quota else f"第 {attempts} 次", uid, err)
        if not self.failing:
            self.failing = True
            self._send(f"⚠️ {bot_name()} 翻譯失敗，新內容暫停推播，每 {os.environ.get('POLL_SECONDS', '300')} 秒重試，"
                       + ("等額度重置，不會放棄。" if quota else f"同一則最多 {max_attempts} 次。") + f"\n原因：{str(err)[:300]}\n恢復後會自動補推。")

    def clear(self, db: sqlite3.Connection, uid: str) -> None:
        self.round_ok = True
        db.execute("DELETE FROM translate_fail WHERE uid=?", (uid,))

    def end_round(self) -> None:
        if self.failing and self.round_ok and not self.round_failed:
            self.failing = False
            self._send(f"✅ {bot_name()} 翻譯恢復，暫停中的內容已補推（已放棄的不會補）。")

    @staticmethod
    def _send(text: str) -> None:
        from notify import send_admin
        try:
            send_admin(text)
        except Exception as e:
            logging.warning("私訊警示失敗：%s", e)


ALERT = TranslateAlert()


def check_comments(db: sqlite3.Connection, artist: dict, community: dict, posts: list[dict], dry_run: bool) -> None:
    """最近 COMMENT_WINDOW_DAYS 天內的成員貼文，檢查底下有沒有新的成員留言。"""
    from translate import TranslateError, translate

    source = f"wvc:{community['id']}"
    if community.get("comments") is False:
        # config 關掉成員留言：不抓不推；清掉初始化紀錄，之後再打開會重新初始化（既有留言只記 seen、不洗版）
        if not dry_run and db.execute("DELETE FROM sources WHERE source=?", (source,)).rowcount:
            db.commit()
        return
    initialized = db.execute("SELECT 1 FROM sources WHERE source=?", (source,)).fetchone()
    if initialized and time.time() - _comments_last_poll.get(source, 0) < int(os.environ.get("COMMENT_POLL_SECONDS", "900")) - 30:
        return
    _comments_last_poll[source] = time.time()
    cutoff = time.time() - COMMENT_WINDOW_DAYS * 86400
    recent = [p for p in posts if datetime.fromisoformat(p["published"]).timestamp() >= cutoff]
    comments = []
    for p in recent:
        try:
            comments += [(p, c) for c in weverse.fetch_artist_comments(p["uid"][4:])]
        except Exception as e:
            logging.warning("抓留言失敗 %s：%s", p["uid"], e)

    if not initialized:
        if not dry_run:
            db.executemany("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?)",
                           [(c["uid"], source, c["body"][:80], None, int(time.time())) for _, c in comments])
            db.execute("INSERT INTO sources VALUES (?,1)", (source,))
            db.commit()
        logging.info("初始化 %s 留言：記錄 %d 則既有留言，不推播", community["label"], len(comments))
        return

    new = [(p, c) for p, c in comments if not db.execute("SELECT 1 FROM seen WHERE uid=?", (c["uid"],)).fetchone()]
    for p, c in sorted(new, key=lambda x: x[1]["created"]):
        # 原貼文我們沒推過（上線前既有、或翻譯放棄）→ 留言也不推，只記 seen（使用者 2026-11-03 決定：沒脈絡的留言不發）
        # 原貼文還沒 seen = 翻譯／推播失敗等下輪重試 → 這則留言也等，下輪再處理
        if not db.execute("SELECT 1 FROM tg_messages WHERE uid=?", (p["uid"],)).fetchone():
            if db.execute("SELECT 1 FROM seen WHERE uid=?", (p["uid"],)).fetchone() and not dry_run:
                db.execute("INSERT INTO seen VALUES (?,?,?,?,?)", (c["uid"], source, c["body"][:80], None, int(time.time())))
                db.commit()
                logging.info("留言略過（原貼文沒推過）%s | %s", c["author"], c["body"][:40])
            continue
        rt = c["reply_to"]
        try:
            zh = translate(c["body"], post=True, context=p.get("body"))
            zh_rt = translate(rt["body"], post=True) if rt else None
            nick = rt.get("nickname") if rt and not rt.get("author") else None
            zh_nick = (translate(nick) or nick) if nick and _mentions_nick(c["body"], nick) else None
        except TranslateError as e:
            zh_post = (db.execute("SELECT zh_title FROM seen WHERE uid=?", (p["uid"],)).fetchone() or [None])[0]
            ctx = [("這則留言", c["body"]), ("它回覆的留言", rt["body"] if rt else None),
                   ("所屬貼文（原文）", p.get("body")), ("所屬貼文（中文）", zh_post)]  # 挑譯法時先給使用者看全文
            ALERT.fail(db, source, {"uid": c["uid"], "title": c["body"], "url": p["url"], "context": ctx}, e)
            continue
        logging.info("新留言（等彙整）%s | %s → %s", c["author"], c["body"], zh)
        if dry_run:
            continue
        data = {"comment": c, "zh": zh, "zh_reply_to": zh_rt, "zh_nickname": zh_nick,
                "membership_only": bool(p.get("membership_only"))}
        db.execute("INSERT OR REPLACE INTO comment_digest VALUES (?,?,?,?)",
                   (c["uid"], p["uid"], json.dumps(data, ensure_ascii=False), int(c["created"] / 1000)))
        db.execute("INSERT INTO seen VALUES (?,?,?,?,?)", (c["uid"], source, c["body"][:80], zh, int(time.time())))
        ALERT.clear(db, c["uid"])
        db.commit()


def _tg_preview(artist: dict, v: dict, zh: str, is_post: bool, platform: str, who: str | None = None) -> str:
    """推 TG 頻道時的文字（跟 send_live／send_weverse_post／send_video 同一套排版）。"""
    from notify import format_live, format_post, format_weverse_post
    tags = artist.get("hashtags")
    if v.get("kind") == "live":
        return format_live(artist["name"], v, zh, tags)
    if is_post:
        return format_weverse_post(artist["name"], v, zh, tags, platform=platform,
                                   link=v.get("url") if platform == "Instagram" else None)
    return format_post(who or artist["name"], v, zh, tags)


def run_once(db: sqlite3.Connection, dry_run: bool) -> None:
    from notify import format_post, send_live, send_video, send_weverse_post, split_threads_post
    from translate import NeedsChoice, TranslateError, translate

    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    ALERT.start_round(dry_run)
    choice.load(db)  # 使用者挑好的譯文、等待中的原文、學到的詞

    def is_seen(uid: str) -> bool:
        return db.execute("SELECT 1 FROM seen WHERE uid=?", (uid,)).fetchone() is not None

    global _ig_last_poll
    ig_due = bool(os.environ.get("META_PAGE_TOKEN")) and \
        time.time() - _ig_last_poll >= int(os.environ.get("IG_POLL_SECONDS", "900")) - 30
    if ig_due:
        _ig_last_poll = time.time()

    for artist in config["artists"]:
        feeds = [
            (f"yt:{ch['id']}", ch["label"], lambda ch=ch: youtube.fetch(ch["id"], is_seen))
            for ch in artist.get("youtube_channels", [])
        ] + [
            (f"wvp:{c['id']}", c["label"], lambda c=c: weverse.fetch_posts(c["id"]))
            for c in artist.get("weverse_communities", [])
        ] + [
            (f"wvn:{c['id']}", f"{c['label']} 官方公告", lambda c=c: weverse.fetch_notices(c["id"], is_seen))
            for c in artist.get("weverse_communities", [])
            if c.get("notices")
        ] + [
            (f"wvl:{c['id']}", f"{c['label']} 直播", lambda c=c: weverse.fetch_lives(c["id"]))
            for c in artist.get("weverse_communities", [])
            if c.get("lives")
        ] + [
            (f"ig:{a['username']}", a["label"], lambda a=a: instagram.fetch_posts(a))
            for a in artist.get("instagram_accounts", [])
            if ig_due
        ]
        communities = {f"wvp:{c['id']}": c for c in artist.get("weverse_communities", [])}
        archive_yt = {f"yt:{ch['id']}" for ch in artist.get("youtube_channels", []) if ch.get("archive")}
        # 頻道層級：threads=false 只推 TG 不發 Threads；author＝成員個人頻道，推播寫「團名 成員 發佈了…」（2026-11-30）
        no_threads = {f"yt:{ch['id']}" for ch in artist.get("youtube_channels", []) if ch.get("threads") is False}
        yt_author = {f"yt:{ch['id']}": ch["author"] for ch in artist.get("youtube_channels", []) if ch.get("author")}
        # Threads 要轉發哪些平台（youtube／weverse／instagram）；沒寫 = 全部。成員留言跟著 weverse
        th_sources = set(artist.get("threads_sources") or ["youtube", "weverse", "instagram"])
        for source, label, fetch in feeds:
            # 直播通知只推 TG 頻道，不發 Threads／FB
            threads_ok = (_PLATFORM[source.split(":")[0]] in th_sources and not source.startswith("wvl:")
                          and source not in no_threads)
            who = f"{artist['name']} {yt_author[source]}" if source in yt_author else artist["name"]  # YouTube 推播開頭
            try:
                videos = fetch()
            except instagram.Throttled as e:
                logging.info("%s", e)
                continue
            except Exception as e:
                logging.warning("抓 %s 失敗：%s", label, e)
                continue

            initialized = db.execute("SELECT 1 FROM sources WHERE source=?", (source,)).fetchone()
            if not initialized:
                # 第一次看到這個頻道：既有影片只記錄、不推
                if not dry_run:
                    db.executemany(
                        "INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?)",
                        [(v["uid"], source, v["title"], None, int(time.time())) for v in videos],
                    )
                    db.execute("INSERT INTO sources VALUES (?,1)", (source,))
                    db.commit()
                logging.info("初始化 %s：記錄 %d 則既有內容，不推播", label, len(videos))
                if source in communities:
                    check_comments(db, artist, communities[source], videos, dry_run)
                continue

            new = [v for v in videos if not db.execute("SELECT 1 FROM seen WHERE uid=?", (v["uid"],)).fetchone()]
            for v in sorted(new, key=lambda x: x["published"]):
                is_post = v["uid"].startswith(("wvp:", "wvn:", "ig:"))
                platform = "Instagram" if v["uid"].startswith("ig:") else "Weverse"
                text_in = v["body"] if is_post else v["title"]
                try:
                    zh = translate(text_in, post=is_post) if text_in.strip() else None
                except TranslateError as e:
                    item = {**v, "context": [("完整原文", text_in)]}
                    if isinstance(e, NeedsChoice) and not e.asked:  # 挑譯法訊息附「各選項最後會發出什麼」（TG 頻道版）
                        item["previews"] = [(f"候選 {i}", _tg_preview(artist, v, c["text"], is_post, platform, who))
                                            for i, c in enumerate(e.candidates, 1)]
                        item["previews"].append(("保留原文", _tg_preview(artist, v, text_in, is_post, platform, who)))
                    ALERT.fail(db, source, item, e)
                    continue
                logging.info("新%s %s | %s → %s", "直播" if v.get("kind") == "live" else "貼文" if is_post else "影片", label, v["title"], zh)
                if dry_run:
                    continue
                try:
                    if v.get("kind") == "live":
                        send_live(artist["name"], v, zh, artist.get("hashtags"))
                        live_archive.enqueue(db, v)  # 回放出來後自動存檔（.env 有設 LIVE_ARCHIVE_DIR 才會）
                    elif is_post:
                        msg_id = send_weverse_post(artist["name"], v, zh, artist.get("hashtags"), platform)
                        db.execute("INSERT OR REPLACE INTO tg_messages VALUES (?,?)", (v["uid"], msg_id))
                    else:
                        send_video(who, v, zh, artist.get("hashtags"))
                        if source in archive_yt:
                            yt_archive.enqueue(db, v)  # 長片自動存檔＋統整＋中文外掛字幕（Shorts 跳過）
                except Exception as e:
                    logging.warning("推播失敗，下輪重試：%s", e)
                    continue
                th_tags = artist.get("hashtags", [])[:1]  # Threads 一篇只吃一個主題標籤，其餘只是文字
                if not threads_ok:
                    pass  # 這個平台不發 Threads（config 的 threads_sources），只推 TG
                elif v.get("membership_only"):
                    logging.info("會員限定，不發 Threads：%s", v["uid"])  # 只推 TG，不排 Threads、不審核（使用者 2026-11-15 決定）
                elif is_post:
                    # 超過 500 字不截斷：切成多段，第 2 段起接在前一段底下當回覆
                    parts = split_threads_post(artist["name"], v, zh, th_tags, platform, notify_threads.TEXT_LIMIT)
                    prev = None
                    for i, part in enumerate(parts):
                        uid = v["uid"] if i == 0 else f"{v['uid']}#{i + 1}"
                        enqueue_threads(db, uid, part, v.get("photos") if i == 0 else None, reply_to_uid=prev)
                        prev = uid
                    if notify_threads.enabled():  # 發 Threads 前先私訊使用者審核（可加評論）
                        review.ask(db, v["uid"], parts[0], len(parts), len(v.get("photos") or []), notify_threads.TEXT_LIMIT,
                                   review_media(v) if review.enabled() else None)
                else:
                    th_text = format_post(who, v, zh, th_tags)
                    enqueue_threads(db, v["uid"], th_text[: notify_threads.TEXT_LIMIT],
                                    [v["thumbnail"]] if v.get("thumbnail") else None)
                db.execute("INSERT INTO seen VALUES (?,?,?,?,?)", (v["uid"], source, v["title"], zh, int(time.time())))
                ALERT.clear(db, v["uid"])
                db.commit()

            if source in communities:
                check_comments(db, artist, communities[source], videos, dry_run)
            if source.startswith("wvl:") and not dry_run:
                live_archive.step(db, videos)
                live_summary.step(db)  # 存好的直播用 Claude Code 產統整＋爆點
            if source in archive_yt and not dry_run:
                yt_archive.step(db)  # 官方 YT 長片：下載、統整、中文外掛字幕（背景一次一支）

    if not dry_run:
        try:
            yt_live.step(db)  # 成員個人 YT 直播：開播就背景錄影，錄完排 yt_archive 統整
        except Exception as e:
            logging.warning("YT 直播錄影檢查失敗：%s", e)
        flush_comment_digest(db)
        flush_threads(db)
        ALERT.end_round()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    load_env()
    db = open_db()
    interval = int(os.environ.get("POLL_SECONDS", "300"))
    if not (args.once or args.dry_run):
        bot_watchdog.start()  # 主迴圈卡住太久就結束，Docker 自動重開
    while True:
        bot_watchdog.kick()
        run_once(db, args.dry_run)
        if args.once or args.dry_run:
            break
        try:
            ig_publish.run(db)  # 時間到的 IG 排程短影音
        except Exception as e:
            logging.warning("IG 排程檢查失敗：%s", e)
        nxt = ig_publish.seconds_to_next(db)  # 有排程快到了就提早醒來，準時發
        review.wait(db, interval if nxt is None else min(interval, nxt + 1))  # 期間長輪詢 TG，處理審核按鈕／評論


if __name__ == "__main__":
    main()
