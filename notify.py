# -*- coding: utf-8 -*-
"""직관 알리미 — 조건에 맞는 경기를 텔레그램으로 알려준다.

  python notify.py            # 실제 발송 (환경변수 필요)
  python notify.py --dry      # 보낼 내용만 출력, 발송·저장 안 함

필요한 환경변수 (GitHub Secrets 로 주입된다)
  TELEGRAM_BOT_TOKEN   BotFather 가 준 토큰
  TELEGRAM_CHAT_ID     알림 받을 채팅 ID (이 ID 가 보낸 명령만 믿는다)

하는 일 (매 실행마다)
  1) 봇이 받은 메시지를 읽어 구독을 처리한다
       [⚙️ 알림 설정] 버튼 → 미니앱(사이트 알림 탭)에서 체크 → [저장]
         → 텔레그램이 web_app_data 로 조건 목록(JSON)을 넘겨준다 → 통째로 교체
       /start · /목록 · /해지 3 · /구독 종목=야구 팀=롯데 지역=수도권 (손으로 쓸 때)
  2) matches.json 의 경기를 구독 조건과 대조해 알림을 보낸다
       [D-14]   경기 14일 전 사전 알림 (전 종목)
       [오픈 임박] 예매 오픈 시각이 24시간 안 (V리그=API 정각 / KBO=구단 관행 추정)
       [예매 중]  예매가 실제로 열림 (K리그=예매 링크 등장 / V리그=오픈 시각 경과)
       KBL·WKBL 은 오픈 시각을 공개하지 않아 D-14 알림만 간다.
  3) 보낸 알림은 alert_state.json 에 적어 같은 알림을 두 번 보내지 않는다.

상태 파일(alert_state.json)은 구독 목록과 발송 기록을 담고, 워크플로가 커밋한다.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
HERE = Path(__file__).resolve().parent
MATCHES = HERE / "matches.json"
STATE = HERE / "alert_state.json"
SITE = "https://nerdlog87.github.io/k-matchboard/"

# ── 지역 판별은 regions.py 한 곳에서 (화면과 같은 기준) ─────────────
from regions import GROUPS, region_of


# ── KBO 구단별 예매 오픈 관행 (일반예매 기준, 홈팀이 결정한다) ─────────
# 제3자 정리 기준의 '추정'이다. 메시지에도 (추정) 을 붙인다.
KBO_OPEN = {  # 홈팀: (경기 며칠 전, "HH:MM")
    "롯데": (14, "14:00"), "LG": (7, "11:00"), "한화": (7, "11:00"),
    "SSG": (5, "11:00"), "삼성": (7, "11:00"), "NC": (7, "11:00"),
    "KT": (7, "16:00"), "KIA": (7, "11:00"), "두산": (7, "11:00"),
    "키움": (7, "14:00"),
}

WD = ["월", "화", "수", "목", "금", "토", "일"]


# ── 텔레그램 ─────────────────────────────────────────────────────────
class TG:
    def __init__(self, token, chat_id, dry):
        self.base = f"https://api.telegram.org/bot{token}" if token else None
        self.chat = str(chat_id or "")
        self.dry = dry or not token

    def updates(self, offset):
        if not self.base:
            return []
        r = requests.get(f"{self.base}/getUpdates",
                         params={"offset": offset, "timeout": 0}, timeout=30)
        r.raise_for_status()
        return r.json().get("result") or []

    def send(self, text, keyboard=None, silent=False):
        """silent=True 면 소리·진동 없이 도착한다 (텔레그램 disable_notification)."""
        if self.dry:
            print("─" * 46 + (" 🔕" if silent else " 🔔"))
            print(text)
            if keyboard:
                print(f"[버튼] {keyboard['keyboard'][0][0]['text']} → {keyboard['keyboard'][0][0]['web_app']['url'][:90]}…")
            return True
        body = {"chat_id": self.chat, "text": text, "disable_web_page_preview": True,
                "disable_notification": bool(silent)}
        if keyboard:
            body["reply_markup"] = keyboard
        r = requests.post(f"{self.base}/sendMessage", timeout=30, json=body)
        if not r.ok:
            print(f"  ! 발송 실패 {r.status_code}: {r.text[:120]}", file=sys.stderr)
        return r.ok


# ── 구독 규칙 ─────────────────────────────────────────────────────────
# 규칙 하나 = 칸(종목·리그·팀·요일)마다 '목록'.
#   같은 칸 안은 "또는", 칸끼리는 "그리고".  여러 규칙끼리는 "또는".
# 예) {"sports": ["야구"], "teams": ["롯데"], "regions": ["서울", "인천", "경기"]}
LIST_KEYS = ("sports", "leagues", "teams", "days", "regions")


def normalize_rule(r):
    """옛 형식(sport/league 문자열)과 미니앱의 짧은 키를 한 모양으로 맞춘다."""
    if not isinstance(r, dict):
        return None
    alias = {"s": "sports", "l": "leagues", "t": "teams", "d": "days", "g": "regions",
             "sport": "sports", "league": "leagues"}
    out = {}
    for k, v in r.items():
        k = alias.get(k, k)
        if k in LIST_KEYS:
            vals = v if isinstance(v, list) else [v]
            vals = [str(x).strip() for x in vals if str(x).strip()][:40]
            if vals:
                out[k] = vals
        elif k in ("region", "c"):            # 옛 형식: 수도권 하나뿐이던 시절
            if v in ("수도권", 1, True):
                out["regions"] = sorted(set(out.get("regions", [])) | set(GROUPS["수도권"]))
        elif k in ("home_only", "h"):
            if v in (1, True):
                out["home_only"] = True
    if out.get("regions"):
        flat = []
        for g in out["regions"]:
            for x in GROUPS.get(g, [g]):
                if x not in flat:
                    flat.append(x)
        out["regions"] = flat
    if out.get("home_only") and not out.get("teams"):
        out.pop("home_only")             # 팀을 안 골랐으면 '홈만'은 의미가 없다
    return out or None


FIELDS = {"종목": "sports", "리그": "leagues", "팀": "teams",
          "지역": "regions", "요일": "days"}


def parse_rule(text):
    """'/구독 종목=야구,축구 팀=롯데 지역=수도권 요일=토,일 홈만' → 규칙 (손으로 쓸 때용)"""
    rule = {}
    for tok in text.split()[1:]:
        if tok == "홈만":
            rule["home_only"] = True
            continue
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if k in FIELDS and v:
            rule[FIELDS[k]] = v.split(",")
    return normalize_rule(rule)


def rule_label(rule):
    out = []
    for key in ("sports", "leagues"):
        if rule.get(key):
            out.append("·".join(rule[key]))
    if rule.get("teams"):
        out.append("팀 " + "·".join(rule["teams"]) + (" (홈만)" if rule.get("home_only") else ""))
    if rule.get("regions"):
        left, parts = set(rule["regions"]), []
        for g, xs in GROUPS.items():              # 통째로 들어간 권역은 이름으로 줄인다
            if set(xs) <= left:
                parts.append(g)
                left -= set(xs)
        out.append("·".join(parts + [x for x in rule["regions"] if x in left]))
    if rule.get("days"):
        out.append("/".join(rule["days"]))
    return " · ".join(out) or "(조건 없음 — 모든 경기)"


def norm(s):
    return re.sub(r"\s+", "", s or "").casefold()


def team_hit(t, side):
    """팀 이름 매칭. 띄어쓰기를 무시한 **양방향** 포함 매칭이되, 함정 하나를 막는다:
    '수원'이 '수원FC'를, '서울'이 '서울E'를 무는 것. 포함된 자리의 바로
    옆 글자가 영문·숫자면 다른 팀(라틴 접미사 구단)으로 보고 거른다.
    양방향인 이유: 같은 팀이 '부산 KCC'/'KCC' 처럼 길고 짧게 섞여 오기 때문.
    """
    t, side = norm(t), norm(side)
    if t == side:
        return True

    def contains(big, small):
        i = big.find(small)
        if i < 0:
            return False
        before = big[i - 1] if i > 0 else ""
        after = big[i + len(small)] if i + len(small) < len(big) else ""
        latin = re.compile(r"[a-z0-9]")
        return not (latin.match(after) or latin.match(before))

    return contains(side, t) or contains(t, side)


def rule_matches(rule, m):
    rule = normalize_rule(rule) or {}
    if rule.get("sports") and m["sport"] not in rule["sports"]:
        return False
    if rule.get("leagues") and m["league"] not in rule["leagues"]:
        return False
    if rule.get("regions") and region_of(m["venue"]) not in rule["regions"]:
        return False
    if rule.get("days"):
        wd = WD[datetime.strptime(m["date"], "%Y-%m-%d").weekday()]
        if wd not in rule["days"]:
            return False
    if rule.get("teams"):
        pool = [m["home"]] if rule.get("home_only") else [m["home"], m["away"]]
        if not any(team_hit(t, side) for t in rule["teams"] for side in pool):
            return False
    return True


def settings_url(subs, updated_at=0):
    """미니앱 주소. 지금 저장된 조건을 ?s= 에 실어 보내 화면이 그 상태로 열리게 한다.
    (# 뒤는 텔레그램이 자기 값을 덧붙이는 자리라 쓰지 않는다)"""
    short = []
    for r in subs:
        r = normalize_rule(r) or {}
        c = {}
        for k, a in (("sports", "s"), ("leagues", "l"), ("teams", "t"), ("days", "d"), ("regions", "g")):
            if r.get(k):
                c[a] = r[k]
        if r.get("home_only"):
            c["h"] = 1
        short.append(c)
    raw = json.dumps(short, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    enc = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{SITE}?view=alert&s={enc}&t={int(updated_at or 0)}"


def setup_keyboard(subs, updated_at=0):
    """봇 채팅 아래에 늘 떠 있는 [⚙️ 알림 설정] 버튼.
    텔레그램은 '이 버튼으로 연 화면'에서만 저장 데이터를 봇에게 넘겨준다."""
    return {"keyboard": [[{"text": "⚙️ 알림 설정", "web_app": {"url": settings_url(subs, updated_at)}}]],
            "resize_keyboard": True, "is_persistent": True}


def subs_summary(subs):
    return "\n".join(f"{i+1}. {rule_label(r)}" for i, r in enumerate(subs)) or "저장된 조건이 없습니다."


# ── 관심 경기 (⭐) ─────────────────────────────────────────────────────
# 경기 알림 메시지에 답장하면 그 경기를 찍어둔다. 찍은 경기만 '예매 하루 전'에 소리 알림이 간다.
# 나머지 알림은 전부 소리 없이 보내므로, 채팅방 알림을 켜둬도 시끄럽지 않다.
UNWATCH_WORDS = {"취소", "해제", "삭제", "빼기", "빼줘", "x", "X", "❌"}


def match_key(m):
    return f"{m['date']}|{m['league']}|{norm(m['home'])}|{norm(m['away'])}"


def find_match_in_text(text, data):
    """답장 대상 메시지 본문에서 경기를 찾는다.
    본문에 '홈 vs 원정' 과 'MM/DD(' 가 함께 있는 경기를 고른다. 예전 형식 메시지에도 통한다."""
    if not text:
        return None
    for m in data["matches"]:
        if f"{m['home']} vs {m['away']}" in text and f"{m['date'][5:].replace('-', '/')}(" in text:
            return m
    return None


def watch_plan(m, open_at, kind, now):
    """찍은 경기에 언제 소리 알림이 갈지 사람 말로."""
    if open_at:
        tag = "" if kind == "정확" else " (구단 관행 기준 추정)"
        if now >= open_at:
            return "이미 예매가 열려 있어요! 위 링크에서 바로 예매하세요."
        return (f"예매 오픈 {open_at.strftime('%m/%d')}({WD[open_at.weekday()]}) "
                f"{open_at.strftime('%H:%M')}{tag}\n오픈 하루 전에 🔔 소리 알림으로 알려드릴게요.")
    if m["sport"] == "축구":
        if m.get("ticketKind") == "shop":
            return "이미 예매가 열려 있어요! 위 링크에서 바로 예매하세요."
        return "예매 페이지가 열리는 순간 🔔 소리 알림으로 알려드릴게요."
    if m["sport"] == "배구":
        return "연맹이 예매 일정을 올리면(보통 경기 5일 전 오픈) 오픈 하루 전에 🔔 알려드릴게요."
    return "이 리그는 예매 오픈 시각이 공개되지 않아서, 경기 7일 전에 🔔 소리 알림으로 알려드릴게요."


def handle_commands(tg, state, data=None, kovo_rows=None, now=None):
    """봇이 받은 메시지를 읽어 구독·관심 경기를 갱신한다. 주인의 chat_id 만 믿는다."""
    changed = False
    data = data or {"matches": []}
    now = now or datetime.now(KST)
    for u in tg.updates(state.get("offset", 0) + 1):
        state["offset"] = max(state.get("offset", 0), u["update_id"])
        msg = u.get("message") or {}
        sender = str((msg.get("chat") or {}).get("id") or "")
        if sender != tg.chat:        # 모르는 사람 메시지는 무시한다
            continue
        text = (msg.get("text") or "").strip()
        subs = state.setdefault("subs", [])

        # ① 미니앱에서 [저장] → 조건 목록을 통째로 바꾼다
        wad = (msg.get("web_app_data") or {}).get("data")
        if wad:
            try:
                payload = json.loads(wad)
                rules = [normalize_rule(r) for r in (payload.get("r") or [])]
                rules = [r for r in rules if r][:20]
            except Exception:
                tg.send("저장 데이터를 읽지 못했습니다. 설정 화면을 다시 열어 저장해주세요.")
                continue
            state["subs"] = rules
            state["updated"] = int(payload.get("at") or time.time())
            changed = True
            tg.send(f"✅ 알림 조건 {len(rules)}개를 저장했습니다\n{subs_summary(rules)}\n\n"
                    "경기 14일 전, 그리고 예매가 열릴 때 알려드릴게요.",
                    keyboard=setup_keyboard(rules, state["updated"]))
            continue

        # ② 경기 알림에 답장 → 관심 경기 찍기 / 빼기
        replied = msg.get("reply_to_message") or {}
        if replied and not text.startswith("/"):
            m = find_match_in_text(replied.get("text") or "", data)
            watch = state.setdefault("watch", {})
            if not m:
                tg.send("어떤 경기인지 찾지 못했어요. 경기 알림 메시지에 답장해주세요.", silent=True)
                continue
            key = match_key(m)
            if text in UNWATCH_WORDS:
                watch.pop(key, None)
                changed = True
                tg.send(f"☆ 관심 경기에서 뺐어요\n{fmt_match(m)}", silent=True)
                continue
            open_at, kind = find_open_time(m, kovo_rows or [])
            # 찍는 순간 이미 열려 있던 축구 경기는 '열렸다' 알림을 따로 또 보내지 않는다
            already = bool(m["sport"] == "축구" and m.get("ticketKind") == "shop")
            watch[key] = {"at": now.isoformat(timespec="seconds"), "already_open": already}
            changed = True
            tg.send(f"⭐ 관심 경기로 찍어뒀어요\n{fmt_match(m)}\n\n{watch_plan(m, open_at, kind, now)}",
                    silent=True)
            continue

        if not text:
            continue
        if text.startswith("/관심"):
            items = []
            for key in sorted(state.get("watch", {})):
                m = next((x for x in data["matches"] if match_key(x) == key), None)
                if m:
                    items.append(f"⭐ {m['date'][5:].replace('-', '/')} {m['league']} · {m['home']} vs {m['away']}")
            tg.send("관심 경기\n" + ("\n".join(items) or "아직 없어요. 경기 알림에 아무 말이나 답장하면 찍혀요."),
                    silent=True)
            continue
        if text.startswith(("/start", "/설정")):
            tg.send("안녕하세요, 직관 알리미입니다! 🏟\n"
                    "아래 [⚙️ 알림 설정] 버튼을 눌러 조건을 고르고 저장하세요.\n"
                    "경기 알림은 소리 없이 오고, 가고 싶은 경기 알림에 답장하면 ⭐ 찍혀서\n"
                    "예매 하루 전에 그 경기만 🔔 소리로 알려드려요. (찍은 목록: /관심)\n"
                    f"\n지금 저장된 조건\n{subs_summary(subs)}",
                    keyboard=setup_keyboard(subs, state.get("updated", 0)))
        elif text.startswith("/목록"):
            tg.send(f"📋 저장된 조건\n{subs_summary(subs)}\n\n"
                    "바꾸려면 [⚙️ 알림 설정] · 하나만 지우려면 /해지 번호",
                    keyboard=setup_keyboard(subs, state.get("updated", 0)))
        elif text.startswith("/해지"):
            mnum = re.search(r"\d+", text)
            if mnum and 1 <= int(mnum.group()) <= len(subs):
                gone = subs.pop(int(mnum.group()) - 1)
                state["updated"] = int(time.time())
                changed = True
                tg.send(f"🗑 지웠습니다: {rule_label(gone)}", keyboard=setup_keyboard(subs, state.get("updated", 0)))
            else:
                tg.send("지울 번호를 못 찾았습니다. /목록 으로 번호를 확인해주세요.")
        elif text.startswith("/구독"):
            rule = parse_rule(text)
            if rule:
                subs.append(rule)
                state["updated"] = int(time.time())
                changed = True
                tg.send(f"✅ 조건 추가 {len(subs)}번\n{rule_label(rule)}", keyboard=setup_keyboard(subs, state.get("updated", 0)))
            else:
                tg.send("조건을 읽지 못했습니다. [⚙️ 알림 설정] 버튼으로 고르는 게 가장 쉬워요.")
    return changed


# ── V리그 예매 오픈 시각 (공개 API) ───────────────────────────────────
def kovo_open_times():
    """(날짜, 정규화된 팀이름들) → 오픈 시각 매핑을 만든다."""
    try:
        r = requests.get("https://user-api.kovo.co.kr/ticket/game-schedules/ticket-buy",
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://kovo.co.kr/",
                                  "Origin": "https://kovo.co.kr", "Accept-Language": "ko"},
                         params={"size": 500, "page": 0, "sort": "playDate,ASC"}, timeout=30)
        r.raise_for_status()
        rows = (r.json().get("payload") or {}).get("content") or []
    except Exception as e:
        print(f"  ! KOVO 예매 정보 조회 실패(이번 회차는 건너뜀): {e}", file=sys.stderr)
        return []
    out = []
    for x in rows:
        d = x.get("playDate") or ""
        opening = x.get("openingTime") or ""
        if len(d) == 8 and opening:
            out.append({
                "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}",
                "title": norm(x.get("subTitle") or x.get("scheduleName") or ""),
                "open": opening,            # "2026-10-31T11:00"
            })
    return out


def find_open_time(m, kovo_rows):
    """경기 하나의 예매 오픈 시각(KST datetime)과 출처를 찾는다."""
    if m["sport"] == "배구":
        d = m["date"]
        for row in kovo_rows:
            if row["date"] == d and norm(m["home"]) in row["title"] and norm(m["away"]) in row["title"]:
                try:
                    return datetime.fromisoformat(row["open"]).replace(tzinfo=KST), "정확"
                except ValueError:
                    pass
        return None, None
    if m["league"] == "KBO 리그":
        for club, (days, hm) in KBO_OPEN.items():
            if norm(club) in norm(m["home"]):
                gd = datetime.strptime(m["date"], "%Y-%m-%d")
                h, mi = hm.split(":")
                return (gd - timedelta(days=days)).replace(
                    hour=int(h), minute=int(mi), tzinfo=KST), "추정"
    return None, None


# ── 알림 만들기 ───────────────────────────────────────────────────────
def fmt_match(m):
    """알림 본문. 마스터가 정한 모양 그대로:
         V리그 남자부 · KB손해보험 vs 대한항공
         11/19(목) 19:00 · 평택이충문화체육관
         🔗 링크                         (링크가 없으면 줄 자체를 뺀다)
    컵대회 단계처럼 경기 메모가 있으면 리그 이름 옆 괄호에만 짧게 붙인다."""
    dt = datetime.strptime(m["date"], "%Y-%m-%d")
    league = f"{m['league']}({m['note']})" if m.get("note") else m["league"]
    lines = [f"{league} · {m['home']} vs {m['away']}",
             f"{m['date'][5:].replace('-', '/')}({WD[dt.weekday()]}) {m['time'] or '시간 미정'}"
             f" · {m['venue'] or '장소 미정'}"]
    if m.get("ticketUrl"):
        lines.append(f"🔗 {m['ticketUrl']}")
    return "\n".join(lines)


def build_alerts(state, data, now, kovo_rows=None):
    """보낼 알림 목록 [(본문, 소리없이?)] 을 만든다.
    구독 조건에 맞는 경기의 일반 알림은 전부 🔕 소리 없이,
    ⭐ 찍어둔 경기의 '예매 하루 전' 알림만 🔔 소리 있게 보낸다."""
    sent = state.setdefault("sent", {})
    subs = state.get("subs", [])
    watch = state.setdefault("watch", {})
    kovo_rows = kovo_rows if kovo_rows is not None else kovo_open_times()
    today = now.date()
    alerts = []
    stamp = now.isoformat(timespec="seconds")

    for m in data["matches"]:
        if m.get("finished"):
            continue
        try:
            gdate = datetime.strptime(m["date"], "%Y-%m-%d").date()
        except ValueError:
            continue
        left = (gdate - today).days
        if left < 0:
            continue
        key = match_key(m)
        watched = key in watch

        # ── ⭐ 찍어둔 경기: 소리 알림 (구독 조건과 무관하게, 날짜가 멀어도) ──
        if watched:
            open_at, kind = find_open_time(m, kovo_rows)
            tag = "" if kind == "정확" else " (추정)"
            if open_at:
                days = (open_at.date() - today).days
                if 0 <= days <= 1 and now < open_at and f"w1|{key}" not in sent:
                    sent[f"w1|{key}"] = stamp
                    when = "오늘" if days == 0 else "내일"
                    alerts.append((f"🔔 ⭐ {when} 예매 오픈 · {open_at.strftime('%H:%M')}{tag}\n{fmt_match(m)}", False))
            elif m["sport"] == "축구":
                if m.get("ticketKind") == "shop" and not watch[key].get("already_open") \
                        and f"wopen|{key}" not in sent:
                    sent[f"wopen|{key}"] = stamp
                    alerts.append((f"🔔 ⭐ 예매 오픈!\n{fmt_match(m)}", False))
            elif m["sport"] == "농구":      # 오픈 시각을 알 길이 없어 경기 7일 전에 알린다
                if left <= 7 and f"w7|{key}" not in sent:
                    sent[f"w7|{key}"] = stamp
                    alerts.append((f"🔔 ⭐ D-{left} · 예매 오픈을 확인하세요\n{fmt_match(m)}", False))

        # ── 구독 조건 알림: 전부 소리 없이 ──
        if left > 15 or not subs or not any(rule_matches(r, m) for r in subs):
            continue

        if left <= 14 and f"pre|{key}" not in sent:
            sent[f"pre|{key}"] = stamp
            alerts.append((f"📅 D-{left} 사전 알림\n{fmt_match(m)}", True))

        open_at, kind = find_open_time(m, kovo_rows)
        if open_at and f"soon|{key}" not in sent and timedelta(0) <= (open_at - now) <= timedelta(hours=24) \
                and not watched:          # 찍은 경기는 위에서 소리로 이미 알린다
            sent[f"soon|{key}"] = stamp
            tag = "" if kind == "정확" else " (추정)"
            when = "오늘" if open_at.date() == today else "내일"
            alerts.append((f"⏰ 예매 오픈 임박 · {when} {open_at.strftime('%H:%M')}{tag}\n{fmt_match(m)}", True))

        opened = (open_at and now >= open_at and kind == "정확") or \
                 (m.get("ticketKind") == "shop" and m["sport"] == "축구")
        if opened and f"open|{key}" not in sent and not (watched and m["sport"] == "축구"):
            sent[f"open|{key}"] = stamp
            alerts.append((f"🎫 예매 오픈\n{fmt_match(m)}", True))

    # 경기가 지난 관심 경기는 정리
    for key in list(watch):
        if key.split("|", 1)[0] < today.isoformat():
            watch.pop(key)
    return alerts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="발송·저장 없이 출력만")
    args = ap.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not args.dry and (not token or not chat):
        sys.exit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 없습니다. --dry 로 시험하세요.")

    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() \
        else {"offset": 0, "subs": [], "sent": {}}
    data = json.loads(MATCHES.read_text(encoding="utf-8"))
    now = datetime.now(KST)
    tg = TG(token, chat, args.dry)

    kovo_rows = kovo_open_times()
    sub_changed = handle_commands(tg, state, data, kovo_rows, now) if not args.dry else False

    alerts = build_alerts(state, data, now, kovo_rows)
    ok = 0
    for text, silent in alerts:     # 헷갈리지 않게 경기·종류별로 따로 보낸다
        ok += 1 if tg.send(text, silent=silent) else 0

    # 6개월 지난 발송 기록은 청소한다
    cutoff = (now - timedelta(days=180)).isoformat()
    state["sent"] = {k: v for k, v in state["sent"].items() if v >= cutoff}

    if not args.dry:
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    loud = sum(1 for _, silent in alerts if not silent)
    print(f"구독 {len(state.get('subs', []))}건 · 관심 {len(state.get('watch', {}))}경기 · "
          f"알림 {len(alerts)}건 (🔔 {loud} · 발송 {ok})"
          + (" · 구독 변경됨" if sub_changed else ""))


if __name__ == "__main__":
    main()
