import argparse
import base64
import datetime
import json
import os
import sqlite3
import sys
import time
from typing import Dict, List, Optional, Tuple

import requests

# 確保 Windows 終端機可以正常印出 Emoji 與 UTF-8 中文字
if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TW_TZ = datetime.timezone(datetime.timedelta(hours=8), name="Asia/Taipei")  # 固定台灣時間，不受執行環境時區影響
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
ESPN_HEADER_URL = "https://site.web.api.espn.com/apis/v2/scoreboard/header"


def load_config(config_path: str = DEFAULT_CONFIG_PATH) -> dict:
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_db_connection(db_path: str) -> sqlite3.Connection:
    full_path = db_path if os.path.isabs(db_path) else os.path.join(BASE_DIR, db_path)
    conn = sqlite3.connect(full_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection, config: dict) -> None:
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS players (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS teams (
            id INTEGER PRIMARY KEY,
            conference TEXT NOT NULL,
            name_zh TEXT NOT NULL,
            name_en TEXT NOT NULL UNIQUE,
            abbr TEXT NOT NULL UNIQUE,
            owner_code TEXT NOT NULL,
            FOREIGN KEY (owner_code) REFERENCES players(code)
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS games (
            game_id TEXT PRIMARY KEY,
            us_date TEXT NOT NULL,
            tw_date TEXT NOT NULL,
            away_team_en TEXT NOT NULL,
            away_team_zh TEXT NOT NULL,
            away_owner_code TEXT NOT NULL,
            away_owner_name TEXT NOT NULL,
            away_score INTEGER NOT NULL,
            home_team_en TEXT NOT NULL,
            home_team_zh TEXT NOT NULL,
            home_owner_code TEXT NOT NULL,
            home_owner_name TEXT NOT NULL,
            home_score INTEGER NOT NULL,
            winner_team_en TEXT NOT NULL,
            winner_team_zh TEXT NOT NULL,
            winner_owner_code TEXT NOT NULL,
            winner_owner_name TEXT NOT NULL,
            loser_team_en TEXT NOT NULL,
            loser_team_zh TEXT NOT NULL,
            loser_owner_code TEXT NOT NULL,
            loser_owner_name TEXT NOT NULL,
            point_diff INTEGER NOT NULL,
            amount_ntd INTEGER NOT NULL,
            is_civil_war INTEGER NOT NULL DEFAULT 0,
            is_nba_cup INTEGER NOT NULL DEFAULT 0,
            telegram_notified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )

    # 向下相容：若舊資料庫尚未有 is_nba_cup 欄位則自動新增
    cur.execute("PRAGMA table_info(games)")
    existing_cols = {r["name"] for r in cur.fetchall()}
    if "is_nba_cup" not in existing_cols:
        cur.execute("ALTER TABLE games ADD COLUMN is_nba_cup INTEGER NOT NULL DEFAULT 0")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS player_standings (
            rank INTEGER NOT NULL,
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            civil_wars INTEGER NOT NULL,
            win_pct REAL NOT NULL,
            net_points INTEGER NOT NULL,
            net_money_ntd INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS team_standings (
            team_id INTEGER PRIMARY KEY,
            conference TEXT NOT NULL,
            name_zh TEXT NOT NULL,
            name_en TEXT NOT NULL,
            abbr TEXT NOT NULL,
            owner_code TEXT NOT NULL,
            owner_name TEXT NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            net_money_ntd INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS nba_cup_games (
            game_id TEXT PRIMARY KEY,
            us_date TEXT NOT NULL,
            tw_date TEXT NOT NULL,
            away_team_zh TEXT NOT NULL,
            away_owners_str TEXT NOT NULL,
            away_score INTEGER NOT NULL,
            home_team_zh TEXT NOT NULL,
            home_owners_str TEXT NOT NULL,
            home_score INTEGER NOT NULL,
            winner_team_zh TEXT NOT NULL,
            winner_owners_str TEXT NOT NULL,
            loser_team_zh TEXT NOT NULL,
            loser_owners_str TEXT NOT NULL,
            point_diff INTEGER NOT NULL,
            unit_amount_ntd INTEGER NOT NULL,
            com_money_change INTEGER NOT NULL,
            summary_text TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS nba_cup_standings (
            rank INTEGER NOT NULL,
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            teams_str TEXT NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            win_pct REAL NOT NULL,
            net_points INTEGER NOT NULL,
            direct_money_ntd INTEGER NOT NULL,
            com_share_ntd INTEGER NOT NULL,
            final_net_money_ntd INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    # 寫入或更新玩家資料
    for code, name in config["players"].items():
        cur.execute(
            "INSERT OR REPLACE INTO players (code, name) VALUES (?, ?)",
            (code, name),
        )

    # 寫入或更新 30 支球隊資料
    for t in config["teams"]:
        cur.execute(
            """
            INSERT OR REPLACE INTO teams (id, conference, name_zh, name_en, abbr, owner_code)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (t["id"], t["conference"], t["name_zh"], t["name_en"], t["abbr"], t["owner"]),
        )

    conn.commit()


def tw_date_to_us_date(tw_date_str: str) -> str:
    """
    台灣時間日期 (YYYY-MM-DD) 轉換為美國 NBA 賽程日期 (YYYY-MM-DD)。
    台灣早上的比賽對應美國東岸前一天晚上的賽程 (TW Date - 1 day)。
    """
    dt = datetime.datetime.strptime(tw_date_str, "%Y-%m-%d").date()
    us_dt = dt - datetime.timedelta(days=1)
    return us_dt.strftime("%Y-%m-%d")


def fetch_regular_season_games_for_tw_date(
    tw_date_str: str, config: dict
) -> List[dict]:
    """
    抓取指定台灣日期 (對應美國前一日賽程) 已完賽的 NBA 例行賽 (season.type == 2)。
    同時支援 ESPN Header API 與 Scoreboard API 雙重備援，避免單一端點回傳空白導致 JSONDecodeError。
    """
    us_date_str = tw_date_to_us_date(tw_date_str)
    yyyymmdd = us_date_str.replace("-", "")
    headers = {"User-Agent": "Mozilla/5.0"}

    events = []
    # 1. 優先使用穩定度最高的 ESPN Header API
    try:
        resp = requests.get(
            ESPN_HEADER_URL,
            params={"sport": "basketball", "league": "nba", "dates": yyyymmdd},
            headers=headers,
            timeout=15,
        )
        if resp.status_code == 200 and resp.text.strip():
            data = resp.json()
            sports = data.get("sports", [])
            if sports and sports[0].get("leagues"):
                events = sports[0]["leagues"][0].get("events", [])
    except Exception:
        events = []

    # 2. 若無資料則備援使用 ESPN Scoreboard API
    if not events:
        try:
            resp = requests.get(
                ESPN_SCOREBOARD_URL,
                params={"dates": yyyymmdd},
                headers=headers,
                timeout=15,
            )
            if resp.status_code == 200 and resp.text.strip():
                data = resp.json()
                events = data.get("events", [])
        except Exception as e:
            print(f"⚠️ 抓取 {tw_date_str} (美東 {us_date_str}) 賽程時發生網路異常，略過該日: {e}")
            return []

    # 建立隊名對照表 (同時支援英文隊名與縮寫)
    team_by_en = {t["name_en"]: t for t in config["teams"]}
    team_by_abbr = {t["abbr"]: t for t in config["teams"]}
    players_map = config["players"]
    bet_per_point = int(config.get("bet_per_point", 5))

    parsed_games = []
    for event in events:
        # 只紀錄例行賽 (seasonType == 2 或 season.type == 2)
        season_type = event.get("seasonType") or event.get("season", {}).get("type")
        if int(season_type or 0) != 2:
            continue

        # 只紀錄已完賽 (completed == True 或 status == 'post')
        full_status_type = event.get("fullStatus", {}).get("type", {})
        status_type = event.get("status", {})
        if isinstance(status_type, dict):
            completed = status_type.get("type", {}).get("completed", False)
        else:
            completed = full_status_type.get("completed", False) or (status_type == "post")

        if not completed:
            continue

        game_id = str(event.get("id"))
        competitors = event.get("competitors")
        if not competitors:
            competitions = event.get("competitions", [])
            if competitions:
                competitors = competitions[0].get("competitors", [])

        if not competitors or len(competitors) != 2:
            continue

        home_comp = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_comp = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        def resolve_team(comp: dict) -> dict:
            t_obj = comp.get("team", comp)
            name_en = t_obj.get("name") or t_obj.get("shortDisplayName") or comp.get("name") or ""
            abbr = t_obj.get("abbreviation") or comp.get("abbreviation") or ""
            if name_en in team_by_en:
                return team_by_en[name_en]
            if abbr in team_by_abbr:
                return team_by_abbr[abbr]
            raise ValueError(f"無法識別球隊: name={name_en}, abbr={abbr}")

        home_team = resolve_team(home_comp)
        away_team = resolve_team(away_comp)

        home_score = int(home_comp.get("score", 0))
        away_score = int(away_comp.get("score", 0))

        home_owner_code = home_team["owner"]
        away_owner_code = away_team["owner"]
        home_owner_name = players_map[home_owner_code]
        away_owner_name = players_map[away_owner_code]

        if home_score > away_score:
            winner_team = home_team
            loser_team = away_team
        else:
            winner_team = away_team
            loser_team = home_team

        winner_owner_code = winner_team["owner"]
        loser_owner_code = loser_team["owner"]
        winner_owner_name = players_map[winner_owner_code]
        loser_owner_name = players_map[loser_owner_code]

        point_diff = abs(home_score - away_score)
        is_civil_war = 1 if (winner_owner_code == loser_owner_code) else 0
        # 內戰時輸贏照算 1勝1敗，但金額互相抵消為 0 元
        amount_ntd = 0 if is_civil_war else point_diff * bet_per_point

        # 判斷是否為 NBA Cup (Emirates NBA Cup / In-Season Tournament) 賽事
        note_str = str(event.get("note") or "")
        notes_list = event.get("notes") or []
        if not notes_list and event.get("competitions"):
            notes_list = event["competitions"][0].get("notes") or []
        combined_notes = (
            note_str
            + " "
            + " ".join(str(n.get("headline") or n.get("text") or "") for n in notes_list if isinstance(n, dict))
        ).lower()
        is_nba_cup = 1 if ("nba cup" in combined_notes or "in-season tournament" in combined_notes) else 0

        parsed_games.append(
            {
                "game_id": game_id,
                "us_date": us_date_str,
                "tw_date": tw_date_str,
                "away_team_en": away_team["name_en"],
                "away_team_zh": away_team["name_zh"],
                "away_owner_code": away_owner_code,
                "away_owner_name": away_owner_name,
                "away_score": away_score,
                "home_team_en": home_team["name_en"],
                "home_team_zh": home_team["name_zh"],
                "home_owner_code": home_owner_code,
                "home_owner_name": home_owner_name,
                "home_score": home_score,
                "winner_team_en": winner_team["name_en"],
                "winner_team_zh": winner_team["name_zh"],
                "winner_owner_code": winner_owner_code,
                "winner_owner_name": winner_owner_name,
                "loser_team_en": loser_team["name_en"],
                "loser_team_zh": loser_team["name_zh"],
                "loser_owner_code": loser_owner_code,
                "loser_owner_name": loser_owner_name,
                "point_diff": point_diff,
                "amount_ntd": amount_ntd,
                "is_civil_war": is_civil_war,
                "is_nba_cup": is_nba_cup,
            }
        )

    return parsed_games


def save_games_to_db(conn: sqlite3.Connection, games: List[dict]) -> int:
    """
    將比賽結果存入 SQLite 資料庫。已存在的 game_id 會更新比數但保留 telegram_notified 狀態。
    回傳新增的比賽場數。
    """
    cur = conn.cursor()
    new_count = 0
    now_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")

    for g in games:
        cur.execute("SELECT telegram_notified FROM games WHERE game_id = ?", (g["game_id"],))
        row = cur.fetchone()
        if row is None:
            new_count += 1
            cur.execute(
                """
                INSERT INTO games (
                    game_id, us_date, tw_date,
                    away_team_en, away_team_zh, away_owner_code, away_owner_name, away_score,
                    home_team_en, home_team_zh, home_owner_code, home_owner_name, home_score,
                    winner_team_en, winner_team_zh, winner_owner_code, winner_owner_name,
                    loser_team_en, loser_team_zh, loser_owner_code, loser_owner_name,
                    point_diff, amount_ntd, is_civil_war, is_nba_cup, telegram_notified, created_at
                ) VALUES (
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, 0, ?
                )
                """,
                (
                    g["game_id"], g["us_date"], g["tw_date"],
                    g["away_team_en"], g["away_team_zh"], g["away_owner_code"], g["away_owner_name"], g["away_score"],
                    g["home_team_en"], g["home_team_zh"], g["home_owner_code"], g["home_owner_name"], g["home_score"],
                    g["winner_team_en"], g["winner_team_zh"], g["winner_owner_code"], g["winner_owner_name"],
                    g["loser_team_en"], g["loser_team_zh"], g["loser_owner_code"], g["loser_owner_name"],
                    g["point_diff"], g["amount_ntd"], g["is_civil_war"], g.get("is_nba_cup", 0), now_str,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE games SET
                    away_score = ?, home_score = ?,
                    winner_team_en = ?, winner_team_zh = ?, winner_owner_code = ?, winner_owner_name = ?,
                    loser_team_en = ?, loser_team_zh = ?, loser_owner_code = ?, loser_owner_name = ?,
                    point_diff = ?, amount_ntd = ?, is_civil_war = ?, is_nba_cup = ?
                WHERE game_id = ?
                """,
                (
                    g["away_score"], g["home_score"],
                    g["winner_team_en"], g["winner_team_zh"], g["winner_owner_code"], g["winner_owner_name"],
                    g["loser_team_en"], g["loser_team_zh"], g["loser_owner_code"], g["loser_owner_name"],
                    g["point_diff"], g["amount_ntd"], g["is_civil_war"], g.get("is_nba_cup", 0),
                    g["game_id"],
                ),
            )

    conn.commit()
    return new_count


def get_nba_cup_data(
    conn: sqlite3.Connection, config: dict, up_to_tw_date: Optional[str] = None
) -> dict:
    """
    計算 NBA Cup 5人特別賽的戰績、每場明細、COM 電腦累積總帳與 5 人平分後的最終淨損益。
    規則：
      - 5位玩家，一人2隊（可重複選隊）：
        FISHER: 76ers, Thunder
        DUNCAN: Spurs, Pistons
        CHRIS : Rockets, Celtics
        ERIC  : Rockets, Spurs
        MATT  : Spurs, Celtics
      - 沒人選的隊伍記為 COM
      - 只統計「至少有一位玩家選的球隊」參與的 NBA Cup 場次（純 COM vs COM 不列入）
      - 每 1 分差 = 5 元台幣；若一隊有多位玩家選，每位玩家各自得/扣完整的分差獎金，對應差額記在 COM 上
      - 最後 COM 的總輸贏平分到 5 位玩家身上（每人分攤 COM_total / 5）
    """
    cup_cfg = config.get("nba_cup", {})
    cup_bet = int(cup_cfg.get("bet_per_point", 5))
    cup_players_map: Dict[str, str] = cup_cfg.get(
        "players",
        {"F": "FISHER", "D": "DUNCAN", "C": "CHRIS", "E": "ERIC", "M": "MATT"},
    )
    player_teams_cfg: Dict[str, List[str]] = cup_cfg.get(
        "player_teams",
        {
            "F": ["76ers", "Thunder"],
            "D": ["Spurs", "Pistons"],
            "C": ["Rockets", "Celtics"],
            "E": ["Rockets", "Spurs"],
            "M": ["Spurs", "Celtics"],
        },
    )

    team_zh_by_en = {t["name_en"]: t["name_zh"] for t in config["teams"]}
    team_abbr_by_en = {t["name_en"]: t["abbr"].lower() for t in config["teams"]}

    # 建立 球隊英文名 -> 選該隊的玩家代號清單
    team_owners_map: Dict[str, List[str]] = {}
    for p_code, t_list in player_teams_cfg.items():
        for t_en in t_list:
            team_owners_map.setdefault(t_en, []).append(p_code)

    # 初始化 5 位玩家的統計結構與各自 2 支球隊的戰績
    players_stat: Dict[str, dict] = {}
    for code, name in cup_players_map.items():
        my_teams = player_teams_cfg.get(code, [])
        players_stat[code] = {
            "code": code,
            "name": name,
            "teams_en": my_teams,
            "teams_zh": [team_zh_by_en.get(t, t) for t in my_teams],
            "team_records": {t: {"wins": 0, "losses": 0, "money": 0, "name_zh": team_zh_by_en.get(t, t), "abbr": team_abbr_by_en.get(t, "nba")} for t in my_teams},
            "wins": 0,
            "losses": 0,
            "net_points": 0,
            "direct_money": 0,
            "com_share": 0,
            "champion_money": 0,
            "champion_won": False,
            "final_money": 0,
            "win_pct": 0.0,
        }

    com_stat = {
        "wins": 0,
        "losses": 0,
        "total_money": 0,
        "excluded_com_vs_com": 0,
    }

    cur = conn.cursor()
    if up_to_tw_date:
        cur.execute(
            "SELECT * FROM games WHERE is_nba_cup = 1 AND tw_date <= ? ORDER BY tw_date DESC, game_id DESC",
            (up_to_tw_date,),
        )
    else:
        cur.execute("SELECT * FROM games WHERE is_nba_cup = 1 ORDER BY tw_date DESC, game_id DESC")

    raw_cup_games = [dict(r) for r in cur.fetchall()]
    valid_cup_games: List[dict] = []

    for g in raw_cup_games:
        aw_en = g["away_team_en"]
        hm_en = g["home_team_en"]
        w_en = g["winner_team_en"]
        l_en = g["loser_team_en"]

        aw_owners = team_owners_map.get(aw_en, [])
        hm_owners = team_owners_map.get(hm_en, [])

        # 純 COM 打 COM 的場次不列出來
        if not aw_owners and not hm_owners:
            com_stat["excluded_com_vs_com"] += 1
            continue

        w_owners = team_owners_map.get(w_en, [])
        l_owners = team_owners_map.get(l_en, [])
        diff = int(g["point_diff"])
        unit_amt = diff * cup_bet

        player_deltas = []
        for c in w_owners:
            players_stat[c]["wins"] += 1
            players_stat[c]["net_points"] += diff
            players_stat[c]["direct_money"] += unit_amt
            if w_en in players_stat[c]["team_records"]:
                players_stat[c]["team_records"][w_en]["wins"] += 1
                players_stat[c]["team_records"][w_en]["money"] += unit_amt
            player_deltas.append((players_stat[c]["name"], unit_amt))

        for c in l_owners:
            players_stat[c]["losses"] += 1
            players_stat[c]["net_points"] -= diff
            players_stat[c]["direct_money"] -= unit_amt
            if l_en in players_stat[c]["team_records"]:
                players_stat[c]["team_records"][l_en]["losses"] += 1
                players_stat[c]["team_records"][l_en]["money"] -= unit_amt
            player_deltas.append((players_stat[c]["name"], -unit_amt))

        # COM 金額變動：與所有玩家本場直接輸贏總和相反，確保總和為 0
        com_change = -(len(w_owners) - len(l_owners)) * unit_amt
        com_stat["total_money"] += com_change
        if not w_owners:
            com_stat["wins"] += 1
        if not l_owners:
            com_stat["losses"] += 1

        aw_owners_str = "、".join(cup_players_map[c] for c in aw_owners) if aw_owners else "COM"
        hm_owners_str = "、".join(cup_players_map[c] for c in hm_owners) if hm_owners else "COM"
        w_owners_str = "、".join(cup_players_map[c] for c in w_owners) if w_owners else "COM"
        l_owners_str = "、".join(cup_players_map[c] for c in l_owners) if l_owners else "COM"

        delta_parts = [f"{pname} {'+' if amt >= 0 else ''}{amt}元" for pname, amt in player_deltas]
        if com_change != 0:
            delta_parts.append(f"COM {'+' if com_change >= 0 else ''}{com_change}元")
        summary_text = " ｜ ".join(delta_parts)

        valid_cup_games.append(
            {
                "game_id": g["game_id"],
                "us_date": g["us_date"],
                "tw_date": g["tw_date"],
                "away_team_en": aw_en,
                "away_team_zh": g["away_team_zh"],
                "away_owners": aw_owners,
                "away_owners_str": aw_owners_str,
                "away_score": g["away_score"],
                "home_team_en": hm_en,
                "home_team_zh": g["home_team_zh"],
                "home_owners": hm_owners,
                "home_owners_str": hm_owners_str,
                "home_score": g["home_score"],
                "winner_team_en": w_en,
                "winner_team_zh": g["winner_team_zh"],
                "winner_owners_str": w_owners_str,
                "loser_team_en": l_en,
                "loser_team_zh": g["loser_team_zh"],
                "loser_owners_str": l_owners_str,
                "point_diff": diff,
                "unit_amount_ntd": unit_amt,
                "com_money_change": com_change,
                "player_deltas": player_deltas,
                "summary_text": summary_text,
            }
        )

    num_players = max(len(players_stat), 1)
    # 因為每分 5 元且共 5 位玩家，com_stat["total_money"] 必為 5 的倍數，平分給 5 人必為整數
    com_share_each = int(round(com_stat["total_money"] / num_players))

    # NBA Cup 冠軍彩金賭注（每人出 100 元，猜中冠軍隊者平分總彩金）
    champ_cfg = cup_cfg.get("champion_bet", {})
    entry_fee = int(champ_cfg.get("entry_fee_ntd", 100))
    champion_team = str(champ_cfg.get("champion_team") or "").strip()
    champion_tw_date = str(champ_cfg.get("champion_tw_date") or "").strip()
    total_pool = entry_fee * len(players_stat)

    champ_active = bool(champion_team)
    if champ_active and up_to_tw_date and champion_tw_date and up_to_tw_date < champion_tw_date:
        champ_active = False

    winner_codes: List[str] = []
    payout_each = 0
    if champ_active:
        winner_codes = [c for c, p in players_stat.items() if champion_team in p["teams_en"]]
        if winner_codes:
            payout_each = int(round(total_pool / len(winner_codes)))
            for c, p in players_stat.items():
                if c in winner_codes:
                    p["champion_won"] = True
                    p["champion_money"] = payout_each - entry_fee
                else:
                    p["champion_money"] = -entry_fee

    standings_list = list(players_stat.values())
    for p in standings_list:
        tot = p["wins"] + p["losses"]
        p["win_pct"] = (p["wins"] / tot * 100.0) if tot > 0 else 0.0
        p["com_share"] = com_share_each
        p["final_money"] = p["direct_money"] + com_share_each + p["champion_money"]

    standings_list.sort(key=lambda x: (x["final_money"], x["direct_money"], x["wins"], -x["losses"]), reverse=True)

    return {
        "standings": standings_list,
        "com": com_stat,
        "com_share_each": com_share_each,
        "games": valid_cup_games,
        "bet_per_point": cup_bet,
        "champion_bet": {
            "entry_fee": entry_fee,
            "total_pool": total_pool,
            "champion_team": champion_team if champ_active else "",
            "champion_team_zh": team_zh_by_en.get(champion_team, champion_team) if champ_active else "",
            "champion_tw_date": champion_tw_date,
            "winner_codes": winner_codes,
            "winner_names": [players_stat[c]["name"] for c in winner_codes],
            "payout_each": payout_each,
            "is_settled": champ_active,
        },
    }


def refresh_standings_tables(conn: sqlite3.Connection, config: Optional[dict] = None) -> None:
    """
    將目前最新累計的玩家戰績、球隊戰績與 NBA Cup 戰績同步寫入資料庫，
    方便直接打開 SQLite 檢視。
    """
    now_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.cursor()

    p_rows = get_standings(conn)
    cur.execute("DELETE FROM player_standings")
    for rank, p in enumerate(p_rows, 1):
        cur.execute(
            """
            INSERT INTO player_standings (
                rank, code, name, wins, losses, civil_wars, win_pct, net_points, net_money_ntd, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rank,
                p["code"],
                p["name"],
                p["wins"],
                p["losses"],
                p["civil_wars"],
                round(p["win_pct"], 2),
                p["net_points"],
                p["net_money"],
                now_str,
            ),
        )

    t_rows = get_team_standings(conn)
    cur.execute("DELETE FROM team_standings")
    for t in t_rows:
        cur.execute(
            """
            INSERT INTO team_standings (
                team_id, conference, name_zh, name_en, abbr, owner_code, owner_name, wins, losses, net_money_ntd, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                t["id"],
                t["conference"],
                t["name_zh"],
                t["name_en"],
                t["abbr"],
                t["owner_code"],
                t["owner_name"],
                t["wins"],
                t["losses"],
                t["net_money"],
                now_str,
            ),
        )

    if config:
        cup_data = get_nba_cup_data(conn, config)
        cur.execute("DELETE FROM nba_cup_games")
        for cg in cup_data["games"]:
            cur.execute(
                """
                INSERT INTO nba_cup_games (
                    game_id, us_date, tw_date,
                    away_team_zh, away_owners_str, away_score,
                    home_team_zh, home_owners_str, home_score,
                    winner_team_zh, winner_owners_str,
                    loser_team_zh, loser_owners_str,
                    point_diff, unit_amount_ntd, com_money_change, summary_text, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cg["game_id"], cg["us_date"], cg["tw_date"],
                    cg["away_team_zh"], cg["away_owners_str"], cg["away_score"],
                    cg["home_team_zh"], cg["home_owners_str"], cg["home_score"],
                    cg["winner_team_zh"], cg["winner_owners_str"],
                    cg["loser_team_zh"], cg["loser_owners_str"],
                    cg["point_diff"], cg["unit_amount_ntd"], cg["com_money_change"], cg["summary_text"], now_str,
                ),
            )

        cur.execute("DELETE FROM nba_cup_standings")
        for rank, cp in enumerate(cup_data["standings"], 1):
            t_str = "、".join(
                f"{r['name_zh']}({r['wins']}-{r['losses']})"
                for r in cp["team_records"].values()
            )
            cur.execute(
                """
                INSERT INTO nba_cup_standings (
                    rank, code, name, teams_str, wins, losses, win_pct, net_points,
                    direct_money_ntd, com_share_ntd, final_net_money_ntd, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rank, cp["code"], cp["name"], t_str,
                    cp["wins"], cp["losses"], round(cp["win_pct"], 2), cp["net_points"],
                    cp["direct_money"], cp["com_share"], cp["final_money"], now_str,
                ),
            )

    conn.commit()


def sync_season_to_date(conn: sqlite3.Connection, target_tw_date: str, config: dict) -> None:
    """
    從開季日 (預設 2026-10-21) 自動補齊到 target_tw_date 的所有已完賽例行賽。
    已經完整寫入資料庫的歷史日期會自動略過不重複抓取，僅針對「資料庫尚無紀錄的日期」與「最近 2 天」進行同步。
    """
    start_str = config.get("season_start_tw_date", "2026-10-21")
    start_dt = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
    end_dt = datetime.datetime.strptime(target_tw_date, "%Y-%m-%d").date()

    cur = conn.cursor()
    cur.execute("SELECT DISTINCT tw_date FROM games")
    existing_dates = {r["tw_date"] for r in cur.fetchall()}

    cur_dt = start_dt
    while cur_dt <= end_dt:
        d_str = cur_dt.strftime("%Y-%m-%d")
        # 距離目標日超過 1 天且資料庫已有該日比賽紀錄者，直接跳過以加速執行
        if d_str in existing_dates and (end_dt - cur_dt).days > 1:
            cur_dt += datetime.timedelta(days=1)
            continue

        games = fetch_regular_season_games_for_tw_date(d_str, config)
        if games:
            save_games_to_db(conn, games)
        cur_dt += datetime.timedelta(days=1)

    refresh_standings_tables(conn, config)


def get_standings(conn: sqlite3.Connection, up_to_tw_date: Optional[str] = None) -> List[dict]:
    """
    計算 6 位玩家的累計戰績（勝、敗、勝率、正負分差、總金額 NT$）。
    """
    cur = conn.cursor()
    cur.execute("SELECT code, name FROM players")
    players = {
        r["code"]: {
            "code": r["code"],
            "name": r["name"],
            "wins": 0,
            "losses": 0,
            "civil_wars": 0,
            "net_points": 0,
            "net_money": 0,
        }
        for r in cur.fetchall()
    }

    if up_to_tw_date:
        cur.execute("SELECT * FROM games WHERE tw_date <= ? ORDER BY tw_date, game_id", (up_to_tw_date,))
    else:
        cur.execute("SELECT * FROM games ORDER BY tw_date, game_id")

    for g in cur.fetchall():
        w_code = g["winner_owner_code"]
        l_code = g["loser_owner_code"]
        diff = int(g["point_diff"])
        amt = int(g["amount_ntd"])
        is_cw = int(g["is_civil_war"])

        # 內戰照常計入 1勝1敗，金額為 0
        players[w_code]["wins"] += 1
        players[l_code]["losses"] += 1

        if is_cw:
            players[w_code]["civil_wars"] += 1
        else:
            players[w_code]["net_points"] += diff
            players[l_code]["net_points"] -= diff
            players[w_code]["net_money"] += amt
            players[l_code]["net_money"] -= amt

    result = list(players.values())
    for p in result:
        total = p["wins"] + p["losses"]
        p["win_pct"] = (p["wins"] / total * 100.0) if total > 0 else 0.0

    # 依總損益金額由高到低排序，同金額則依勝場數排序
    result.sort(key=lambda x: (x["net_money"], x["wins"], -x["losses"]), reverse=True)
    return result


def get_team_standings(conn: sqlite3.Connection, up_to_tw_date: Optional[str] = None) -> List[dict]:
    """
    計算各支球隊的戰績與為主人貢獻的損益。
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT t.id, t.conference, t.name_zh, t.name_en, t.abbr, t.owner_code, p.name AS owner_name
        FROM teams t
        JOIN players p ON t.owner_code = p.code
        ORDER BY t.id
        """
    )
    teams = {
        r["name_en"]: {
            "id": r["id"],
            "conference": r["conference"],
            "name_zh": r["name_zh"],
            "name_en": r["name_en"],
            "abbr": r["abbr"],
            "owner_code": r["owner_code"],
            "owner_name": r["owner_name"],
            "wins": 0,
            "losses": 0,
            "net_money": 0,
        }
        for r in cur.fetchall()
    }

    if up_to_tw_date:
        cur.execute("SELECT * FROM games WHERE tw_date <= ?", (up_to_tw_date,))
    else:
        cur.execute("SELECT * FROM games")

    for g in cur.fetchall():
        w_en = g["winner_team_en"]
        l_en = g["loser_team_en"]
        amt = int(g["amount_ntd"])
        teams[w_en]["wins"] += 1
        teams[l_en]["losses"] += 1
        teams[w_en]["net_money"] += amt
        teams[l_en]["net_money"] -= amt

    return list(teams.values())


def generate_html_report(
    conn: sqlite3.Connection,
    tw_date_str: str,
    config: dict,
    output_path: Optional[str] = None,
) -> str:
    """
    產生 Workspace Analytics 風格（淺色白卡 + 互動式圖表分析儀表板）的 HTML 報表 (report.html)。
    包含：
      - 左側白色導覽側邊欄 + 頂部即時關鍵字搜尋框
      - 第一排：4 張帶彩色圓角圖示的 KPI 指標卡
      - 第二排：左 2/3 藍色漸層折線圖 (每日累計損益走勢) + 右 1/3 環狀圓餅圖 (各玩家勝場佔比)
      - 第三排：左 1/3 直條圖 (各玩家淨損益比較) + 中 1/3 橫向進度條 (各玩家勝率排行) + 右 1/3 最佳表現球隊榜
      - 下方完整附上：6人累計戰績總表、每日對戰計分明細、6x6 對戰損益矩陣、30 隊分隊卡片
    """
    if output_path is None:
        output_path = os.path.join(BASE_DIR, "report.html")

    cur = conn.cursor()
    cur.execute("SELECT * FROM games WHERE tw_date <= ? ORDER BY tw_date DESC, game_id DESC", (tw_date_str,))
    all_games = [dict(r) for r in cur.fetchall()]

    standings = get_standings(conn, up_to_tw_date=tw_date_str)
    team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str)

    teams_by_owner: Dict[str, List[dict]] = {}
    team_abbr_by_en: Dict[str, str] = {}
    for t in team_rows:
        teams_by_owner.setdefault(t["owner_code"], []).append(t)
        team_abbr_by_en[t["name_en"]] = t["abbr"].lower()

    def logo_url(team_en: str) -> str:
        abbr = team_abbr_by_en.get(team_en, "nba")
        return f"https://a.espncdn.com/i/teamlogos/nba/500/{abbr}.png"

    owner_colors = {
        "D": "#2563eb",  # 皇家藍
        "E": "#8b5cf6",  # 亮紫
        "L": "#10b981",  # 翡翠綠
        "C": "#f59e0b",  # 琥珀橘
        "F": "#ec4899",  # 玫瑰粉
        "M": "#06b6d4",  # 湖水青
    }

    # 計算每日累計損益走勢 (供折線圖使用：季賽 + NBA Cup 總和)
    all_dates_asc = sorted({g["tw_date"] for g in all_games})
    if not all_dates_asc:
        all_dates_asc = [tw_date_str]

    players_codes = [p["code"] for p in standings]
    player_names = {p["code"]: p["name"] for p in standings}

    cup_cfg = config.get("nba_cup", {})
    cup_bet_pt = int(cup_cfg.get("bet_per_point", config.get("bet_per_point", 5)))
    cup_players_cfg: Dict[str, str] = cup_cfg.get(
        "players",
        {"F": "FISHER", "D": "DUNCAN", "C": "CHRIS", "E": "ERIC", "M": "MATT"},
    )
    cup_teams_by_player: Dict[str, List[str]] = cup_cfg.get("player_teams") or cup_cfg.get(
        "teams_by_player",
        {
            "F": ["76ers", "Thunder"],
            "D": ["Spurs", "Pistons"],
            "C": ["Rockets", "Celtics"],
            "E": ["Rockets", "Spurs"],
            "M": ["Spurs", "Celtics"],
        },
    )
    cup_owners_map: Dict[str, List[str]] = {}
    for cp_code, ct_list in cup_teams_by_player.items():
        for ct_en in ct_list:
            cup_owners_map.setdefault(ct_en, []).append(cp_code)

    champ_cfg = cup_cfg.get("champion_bet", {})
    champ_entry_fee = int(champ_cfg.get("entry_fee_ntd", 100))
    champ_team = str(champ_cfg.get("champion_team") or "").strip()
    champ_tw_date = str(champ_cfg.get("champion_tw_date") or "").strip()
    champ_winners = [c for c, t_list in cup_teams_by_player.items() if champ_team and champ_team in t_list]
    champ_pool = champ_entry_fee * len(cup_players_cfg)
    champ_payout = int(round(champ_pool / len(champ_winners))) if champ_winners else 0
    champ_deltas: Dict[str, int] = {}
    if champ_team and champ_winners:
        for c in cup_players_cfg:
            champ_deltas[c] = (champ_payout - champ_entry_fee) if c in champ_winners else -champ_entry_fee

    daily_cum_money: Dict[str, List[int]] = {c: [] for c in players_codes}
    daily_reg_money: Dict[str, List[int]] = {c: [] for c in players_codes}
    daily_cup_money: Dict[str, List[int]] = {c: [] for c in players_codes}
    running_money: Dict[str, int] = {c: 0 for c in players_codes}
    running_cup_direct: Dict[str, int] = {c: 0 for c in cup_players_cfg}
    running_cup_com: int = 0
    num_cup_players = max(len(cup_players_cfg), 1)

    for d in all_dates_asc:
        day_g = [g for g in all_games if g["tw_date"] == d]
        for g in day_g:
            if not g["is_civil_war"]:
                w = g["winner_owner_code"]
                l = g["loser_owner_code"]
                amt = int(g["amount_ntd"])
                running_money[w] += amt
                running_money[l] -= amt

            # 若該場為 NBA Cup 且至少有一方為玩家所選球隊，同步累加 NBA Cup 損益
            if g.get("is_nba_cup"):
                aw_owners = cup_owners_map.get(g["away_team_en"], [])
                hm_owners = cup_owners_map.get(g["home_team_en"], [])
                if aw_owners or hm_owners:
                    w_owners = cup_owners_map.get(g["winner_team_en"], [])
                    l_owners = cup_owners_map.get(g["loser_team_en"], [])
                    u_amt = int(g["point_diff"]) * cup_bet_pt
                    for wc in w_owners:
                        running_cup_direct[wc] += u_amt
                    for lc in l_owners:
                        running_cup_direct[lc] -= u_amt
                    running_cup_com += -(len(w_owners) - len(l_owners)) * u_amt

        com_share_d = int(round(running_cup_com / num_cup_players))
        champ_settled_d = bool(champ_deltas) and (not champ_tw_date or d >= champ_tw_date)
        for c in players_codes:
            reg_val = running_money[c]
            champ_val = champ_deltas.get(c, 0) if (champ_settled_d and c in cup_players_cfg) else 0
            cup_val = (running_cup_direct[c] + com_share_d + champ_val) if c in cup_players_cfg else 0
            daily_reg_money[c].append(reg_val)
            daily_cup_money[c].append(cup_val)
            daily_cum_money[c].append(reg_val + cup_val)

    # 計算對戰矩陣
    h2h_money: Dict[str, Dict[str, int]] = {
        c1: {c2: 0 for c2 in players_codes} for c1 in players_codes
    }
    h2h_wl: Dict[str, Dict[str, Tuple[int, int]]] = {
        c1: {c2: (0, 0) for c2 in players_codes} for c1 in players_codes
    }
    for g in all_games:
        w = g["winner_owner_code"]
        l = g["loser_owner_code"]
        amt = int(g["amount_ntd"])
        if w != l:
            h2h_money[w][l] += amt
            h2h_money[l][w] -= amt
            wc, lc = h2h_wl[w][l]
            h2h_wl[w][l] = (wc + 1, lc)
            lwc, llc = h2h_wl[l][w]
            h2h_wl[l][w] = (lwc, llc + 1)

    # KPI 數據計算
    total_games_count = len(all_games)
    total_money_pool = sum(int(g["amount_ntd"]) for g in all_games)
    top_money_player = standings[0] if standings else {"name": "-", "net_money": 0, "wins": 0, "losses": 0, "net_points": 0}
    best_winrate_player = max(standings, key=lambda x: (x["win_pct"], x["wins"])) if standings else top_money_player

    max_diff_game = max(all_games, key=lambda g: g["point_diff"]) if all_games else None
    if max_diff_game:
        max_game_val = f"NT$ {max_diff_game['amount_ntd']:,}"
        max_game_sub = f"↑ 最大分差 {max_diff_game['point_diff']}分 ({max_diff_game['winner_team_zh']} 勝 {max_diff_game['loser_team_zh']})"
    else:
        max_game_val = "NT$ 0"
        max_game_sub = "尚無完賽紀錄"

    # Top Performing Teams (依貢獻金額與勝場排序前 6 名)
    top_teams = sorted(
        team_rows,
        key=lambda t: (t["net_money"], t["wins"], -t["losses"]),
        reverse=True,
    )[:6]

    top_teams_rows_html = []
    for t in top_teams:
        sign = "+" if t["net_money"] >= 0 else ""
        cls = "growth-pos" if t["net_money"] >= 0 else "growth-neg"
        arrow = "↑" if t["net_money"] >= 0 else "↓"
        top_teams_rows_html.append(
            f"""
            <tr>
                <td>
                    <div class="tp-team">
                        <img src="{logo_url(t['name_en'])}" alt="{t['name_zh']}" onerror="this.style.display='none'">
                        <div>
                            <div class="tp-name">{t['name_zh']}</div>
                            <div class="tp-owner">{t['owner_name']} ({t['owner_code']})</div>
                        </div>
                    </div>
                </td>
                <td class="tp-wl">{t['wins']}勝 {t['losses']}敗</td>
                <td class="tp-growth {cls}">{arrow} {sign}${t['net_money']:,}</td>
            </tr>
            """
        )

    # 各玩家勝率進度條
    winrate_bars_html = []
    for p in sorted(standings, key=lambda x: (x["win_pct"], x["wins"]), reverse=True):
        c = owner_colors.get(p["code"], "#2563eb")
        winrate_bars_html.append(
            f"""
            <div class="device-row">
                <div class="device-icon" style="background:{c}15;color:{c}">{p['code']}</div>
                <div class="device-body">
                    <div class="device-top">
                        <span class="device-name">{p['name']} <small>({p['wins']}勝 {p['losses']}敗)</small></span>
                        <span class="device-pct">{p['win_pct']:.1f}%</span>
                    </div>
                    <div class="device-track">
                        <div class="device-fill" style="width:{max(p['win_pct'], 4):.1f}%;background:{c}"></div>
                    </div>
                </div>
            </div>
            """
        )

    # Donut Chart 圖例列表 (各玩家勝場佔比)
    total_wins_all = max(sum(p["wins"] for p in standings), 1)
    donut_legend_html = []
    for p in standings:
        c = owner_colors.get(p["code"], "#2563eb")
        share_pct = round(p["wins"] / total_wins_all * 100)
        sign = "+" if p["net_money"] >= 0 else ""
        donut_legend_html.append(
            f"""
            <div class="legend-item">
                <div class="legend-left">
                    <span class="legend-dot" style="background:{c}"></span>
                    <span class="legend-name">{p['name']} ({p['wins']}勝)</span>
                </div>
                <div class="legend-right">
                    <b>{share_pct}%</b>
                    <small class="{'pos-txt' if p['net_money']>=0 else 'neg-txt'}">({sign}${p['net_money']})</small>
                </div>
            </div>
            """
        )

    # 6 人完整排行榜 HTML
    standings_table_html = []
    for idx, p in enumerate(standings, 1):
        badge = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"#{idx}"
        c = owner_colors.get(p["code"], "#2563eb")
        msign = "+" if p["net_money"] > 0 else ""
        psign = "+" if p["net_points"] > 0 else ""
        mcls = "pos-txt" if p["net_money"] > 0 else ("neg-txt" if p["net_money"] < 0 else "muted-txt")

        chips = []
        for t in teams_by_owner.get(p["code"], []):
            tsign = "+" if t["net_money"] > 0 else ""
            tcls = "pos-txt" if t["net_money"] > 0 else ("neg-txt" if t["net_money"] < 0 else "muted-txt")
            chips.append(
                f'<span class="team-pill">'
                f'<img src="{logo_url(t["name_en"])}" alt="{t["name_zh"]}">'
                f'{t["name_zh"]} <b>{t["wins"]}-{t["losses"]}</b> '
                f'<span class="{tcls}">({tsign}${t["net_money"]})</span>'
                f"</span>"
            )

        standings_table_html.append(
            f"""
            <tr>
                <td class="rk-col">{badge}</td>
                <td>
                    <div class="p-info">
                        <span class="p-avatar" style="background:{c}">{p['code']}</span>
                        <div>
                            <div class="p-title">{p['name']}</div>
                            <div class="p-sub">內戰 {p['civil_wars']} 場</div>
                        </div>
                    </div>
                </td>
                <td><b>{p['wins']}</b> 勝 <b>{p['losses']}</b> 敗</td>
                <td>
                    <div class="mini-pct">
                        <span>{p['win_pct']:.1f}%</span>
                        <div class="mini-bar"><div style="width:{p['win_pct']:.1f}%;background:{c}"></div></div>
                    </div>
                </td>
                <td>{psign}{p['net_points']} 分</td>
                <td class="money-col {mcls}">{msign}NT$ {p['net_money']:,}</td>
                <td><div class="pills-wrap">{"".join(chips)}</div></td>
            </tr>
            """
        )

    # 每日對戰卡片 HTML (預設選取最新一天的賽事)
    all_dates_desc = sorted({g["tw_date"] for g in all_games}, reverse=True)
    default_date_filter = all_dates_desc[0] if all_dates_desc else "ALL"

    date_btns_html = []
    for idx, d in enumerate(all_dates_desc):
        cnt = len([g for g in all_games if g["tw_date"] == d])
        active_cls = " active" if idx == 0 else ""
        latest_tag = "🔥 最新 · " if idx == 0 else ""
        date_btns_html.append(
            f'<button class="tab-btn{active_cls}" onclick="filterGames(\'{d}\', this)">{latest_tag}{d} ({cnt}場)</button>'
        )
    date_btns_html.append(
        f'<button class="tab-btn" onclick="filterGames(\'ALL\', this)">全部歷史日期 ({total_games_count}場)</button>'
    )

    game_cards_html = []
    bet_per_point = int(config.get("bet_per_point", 5))
    for g in all_games:
        aw_win = g["away_score"] > g["home_score"]
        hm_win = g["home_score"] > g["away_score"]
        aw_c = owner_colors.get(g["away_owner_code"], "#64748b")
        hm_c = owner_colors.get(g["home_owner_code"], "#64748b")

        if g["is_civil_war"]:
            footer_html = (
                f'<div class="g-foot civil">'
                f'🤝 <b>{g["winner_owner_name"]} 內戰</b>（{g["winner_team_zh"]} 贏 {g["point_diff"]} 分）➔ 記 1勝1敗 / <b>NT$ 0</b>'
                f"</div>"
            )
        else:
            footer_html = (
                f'<div class="g-foot">'
                f'<span>🏆 <b>{g["winner_owner_name"]}</b> ({g["winner_team_zh"]}) 贏 <b>{g["point_diff"]}</b> 分</span>'
                f'<div class="g-badges">'
                f'<span class="badge-pos">{g["winner_owner_name"]} +${g["amount_ntd"]}</span>'
                f'<span class="badge-neg">{g["loser_owner_name"]} -${g["amount_ntd"]}</span>'
                f"</div></div>"
            )

        search_key = f"{g['tw_date']} {g['away_team_zh']} {g['away_team_en']} {g['away_owner_name']} {g['home_team_zh']} {g['home_team_en']} {g['home_owner_name']}".lower()
        init_display = "flex" if g["tw_date"] == default_date_filter else "none"
        game_cards_html.append(
            f"""
            <div class="match-card" style="display:{init_display}" data-date="{g['tw_date']}" data-search="{search_key}">
                <div class="m-head">
                    <span>📅 台灣 {g['tw_date']}（美東 {g['us_date']}）</span>
                    <span>分差 {g['point_diff']} 分 × ${bet_per_point}</span>
                </div>
                <div class="m-body">
                    <div class="m-team {'win' if aw_win else ''}">
                        <img src="{logo_url(g['away_team_en'])}" alt="{g['away_team_zh']}">
                        <div class="m-meta">
                            <div class="m-tname">{g['away_team_zh']} <small>{g['away_team_en']}</small></div>
                            <span class="m-owner" style="background:{aw_c}15;color:{aw_c}">{g['away_owner_code']} · {g['away_owner_name']}</span>
                        </div>
                        <div class="m-score">{g['away_score']}</div>
                    </div>
                    <div class="m-vs">VS</div>
                    <div class="m-team right {'win' if hm_win else ''}">
                        <div class="m-score">{g['home_score']}</div>
                        <div class="m-meta right">
                            <div class="m-tname"><small>{g['home_team_en']}</small> {g['home_team_zh']}</div>
                            <span class="m-owner" style="background:{hm_c}15;color:{hm_c}">{g['home_owner_code']} · {g['home_owner_name']}</span>
                        </div>
                        <img src="{logo_url(g['home_team_en'])}" alt="{g['home_team_zh']}">
                    </div>
                </div>
                {footer_html}
            </div>
            """
        )

    # 6x6 對戰損益矩陣
    matrix_th = "".join(
        f'<th><span class="p-avatar xs" style="background:{owner_colors.get(c, "#2563eb")}">{c}</span> {player_names[c]}</th>'
        for c in players_codes
    )
    matrix_trs = []
    for c1 in players_codes:
        tds = []
        for c2 in players_codes:
            if c1 == c2:
                tds.append('<td class="mx-self">—</td>')
            else:
                val = h2h_money[c1][c2]
                w_cnt, l_cnt = h2h_wl[c1][c2]
                cls = "mx-pos" if val > 0 else ("mx-neg" if val < 0 else "mx-zero")
                sign = "+" if val > 0 else ""
                tds.append(
                    f'<td class="{cls}">'
                    f'<div class="mx-v">{sign}${val}</div>'
                    f'<div class="mx-s">{w_cnt}勝 {l_cnt}敗</div>'
                    f"</td>"
                )
        c1_color = owner_colors.get(c1, "#2563eb")
        matrix_trs.append(
            f'<tr><td class="mx-head"><span class="p-avatar xs" style="background:{c1_color}">{c1}</span> <b>{player_names[c1]}</b></td>{"".join(tds)}</tr>'
        )

    # 6 人旗下 30 支球隊卡片
    roster_cards_html = []
    for p in standings:
        code = p["code"]
        c = owner_colors.get(code, "#2563eb")
        msign = "+" if p["net_money"] >= 0 else ""
        t_rows = []
        for t in teams_by_owner.get(code, []):
            tsign = "+" if t["net_money"] >= 0 else ""
            tcls = "pos-txt" if t["net_money"] > 0 else ("neg-txt" if t["net_money"] < 0 else "muted-txt")
            t_rows.append(
                f"""
                <div class="r-item">
                    <div class="r-left">
                        <img src="{logo_url(t['name_en'])}" alt="{t['name_zh']}">
                        <div>
                            <div class="r-tname">{t['name_zh']} <small>{t['name_en']}</small></div>
                            <span class="r-conf {'east' if t['conference']=='東區' else 'west'}">{t['conference']}</span>
                        </div>
                    </div>
                    <div class="r-right">
                        <div class="r-wl">{t['wins']}勝 {t['losses']}敗</div>
                        <div class="r-money {tcls}">{tsign}NT$ {t['net_money']}</div>
                    </div>
                </div>
                """
            )
        roster_cards_html.append(
            f"""
            <div class="r-card">
                <div class="r-head">
                    <div class="p-info">
                        <span class="p-avatar" style="background:{c}">{code}</span>
                        <div>
                            <div class="p-title">{p['name']}</div>
                            <div class="p-sub">{p['wins']}勝 {p['losses']}敗 ({p['win_pct']:.1f}%)</div>
                        </div>
                    </div>
                    <div class="r-total {'pos-txt' if p['net_money']>=0 else 'neg-txt'}">{msign}NT$ {p['net_money']:,}</div>
                </div>
                <div class="r-list">{"".join(t_rows)}</div>
            </div>
            """
        )

    # ==================== NBA Cup 5人特別賽資料與 HTML 組裝 ====================
    cup_data = get_nba_cup_data(conn, config, up_to_tw_date=tw_date_str)
    cup_standings = cup_data["standings"]
    cup_com = cup_data["com"]
    cup_share_each = cup_data["com_share_each"]
    cup_games = cup_data["games"]
    cup_bet = cup_data["bet_per_point"]
    cup_champ = cup_data.get("champion_bet", {})
    cup_money_by_code = {cp["code"]: cp["final_money"] for cp in cup_standings}

    # 準備傳給 Chart.js 的 JSON 資料（圖一：季賽 + NBA Cup 每日累計總和）
    chart_dates_json = json.dumps([d[5:] for d in all_dates_asc], ensure_ascii=False)
    chart_datasets = []
    for p in standings:
        c = owner_colors.get(p["code"], "#2563eb")
        chart_datasets.append(
            {
                "code": p["code"],
                "label": f"{p['name']} ({p['code']})",
                "data": daily_cum_money[p["code"]],
                "regData": daily_reg_money[p["code"]],
                "cupData": daily_cup_money[p["code"]],
                "borderColor": c,
                "backgroundColor": c + "20",
            }
        )
    chart_datasets_json = json.dumps(chart_datasets, ensure_ascii=False)

    # 圖二：各玩家累計淨損益（顯示 季賽 + NBA Cup 總和，並附帶小字顯示季賽與 Cup 個別金額）
    combined_players = []
    for p in standings:
        code = p["code"]
        reg_m = int(p["net_money"])
        cup_m = int(cup_money_by_code.get(code, 0))
        tot_m = reg_m + cup_m
        combined_players.append(
            {
                "code": code,
                "name": p["name"],
                "wins": p["wins"],
                "losses": p["losses"],
                "net_points": p["net_points"],
                "reg_money": reg_m,
                "cup_money": cup_m,
                "total_money": tot_m,
                "in_cup": code in cup_money_by_code,
            }
        )
    combined_players.sort(key=lambda x: (x["total_money"], x["reg_money"]), reverse=True)
    top_combined = combined_players[0] if combined_players else {
        "name": "-", "total_money": 0, "reg_money": 0, "cup_money": 0, "wins": 0, "losses": 0, "net_points": 0
    }
    top_tot_sign = "+" if top_combined["total_money"] >= 0 else ""
    top_reg_sign = "+" if top_combined["reg_money"] >= 0 else ""
    top_cup_sign = "+" if top_combined["cup_money"] >= 0 else ""
    top_tot_color = "#2563eb" if top_combined["total_money"] >= 0 else "#ef4444"

    bar_labels_json = json.dumps([cp["name"] for cp in combined_players], ensure_ascii=False)
    bar_values_json = json.dumps([cp["total_money"] for cp in combined_players])
    bar_reg_values_json = json.dumps([cp["reg_money"] for cp in combined_players])
    bar_cup_values_json = json.dumps([cp["cup_money"] for cp in combined_players])
    bar_colors_json = json.dumps(
        ["#2563eb" if cp["total_money"] >= 0 else "#f43f5e" for cp in combined_players]
    )

    bar_breakdown_items_html = []
    for cp in combined_players:
        tot_m = cp["total_money"]
        reg_m = cp["reg_money"]
        cup_m = cp["cup_money"]
        tot_sign = "+" if tot_m >= 0 else ""
        reg_sign = "+" if reg_m >= 0 else ""
        cup_sign = "+" if cup_m >= 0 else ""
        tot_cls = "pos-txt" if tot_m > 0 else ("neg-txt" if tot_m < 0 else "muted-txt")
        bar_breakdown_items_html.append(
            f"""
            <div class="np-item">
                <div class="np-name">{cp['name']}</div>
                <div class="np-total {tot_cls}">{tot_sign}${tot_m:,}</div>
                <div class="np-sub">季賽 {reg_sign}${reg_m:,}</div>
                <div class="np-sub">Cup {cup_sign}${cup_m:,}</div>
            </div>
            """
        )

    donut_labels_json = json.dumps([p["name"] for p in standings], ensure_ascii=False)
    donut_values_json = json.dumps([p["wins"] for p in standings])
    donut_colors_json = json.dumps([owner_colors.get(p["code"], "#2563eb") for p in standings])

    now_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    top_sign = "+" if top_money_player["net_money"] >= 0 else ""
    public_url = config.get("public_web_url", "https://christw228-afk.github.io/NBA2026/")

    player_select_options = ['<option value="ALL">全部玩家走勢比較</option>']
    for p in standings:
        player_select_options.append(f'<option value="{p["code"]}">{p["name"]} ({p["code"]}) 單獨走勢</option>')

    cup_top = cup_standings[0] if cup_standings else {"name": "-", "final_money": 0, "wins": 0, "losses": 0}
    cup_top_sign = "+" if cup_top["final_money"] >= 0 else ""
    com_total_val = cup_com["total_money"]
    com_total_sign = "+" if com_total_val >= 0 else ""
    cup_share_sign = "+" if cup_share_each >= 0 else ""

    cup_table_rows_html = []
    for idx, cp in enumerate(cup_standings, 1):
        badge = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"#{idx}"
        c = owner_colors.get(cp["code"], "#2563eb")
        d_sign = "+" if cp["direct_money"] > 0 else ""
        s_sign = "+" if cp["com_share"] > 0 else ""
        f_sign = "+" if cp["final_money"] > 0 else ""
        d_cls = "pos-txt" if cp["direct_money"] > 0 else ("neg-txt" if cp["direct_money"] < 0 else "muted-txt")
        s_cls = "pos-txt" if cp["com_share"] > 0 else ("neg-txt" if cp["com_share"] < 0 else "muted-txt")
        f_cls = "pos-txt" if cp["final_money"] > 0 else ("neg-txt" if cp["final_money"] < 0 else "muted-txt")

        t_chips = []
        for t_en, tr in cp["team_records"].items():
            tsign = "+" if tr["money"] > 0 else ""
            tcls = "pos-txt" if tr["money"] > 0 else ("neg-txt" if tr["money"] < 0 else "muted-txt")
            t_chips.append(
                f'<span class="team-pill">'
                f'<img src="{logo_url(t_en)}" alt="{tr["name_zh"]}">'
                f'{tr["name_zh"]} <b>{tr["wins"]}-{tr["losses"]}</b> '
                f'<span class="{tcls}">({tsign}${tr["money"]})</span>'
                f"</span>"
            )

        ch_m = int(cp.get("champion_money", 0))
        if cup_champ.get("is_settled"):
            ch_sign = "+" if ch_m > 0 else ""
            ch_cls = "pos-txt" if ch_m > 0 else ("neg-txt" if ch_m < 0 else "muted-txt")
            champ_td_html = f'<td class="money-col {ch_cls}">{ch_sign}NT$ {ch_m:,}</td>'
        else:
            champ_td_html = '<td class="money-col muted-txt" style="font-size:0.82rem">投入 $100<br><small>(待開獎)</small></td>'

        cup_table_rows_html.append(
            f"""
            <tr>
                <td class="rk-col">{badge}</td>
                <td>
                    <div class="p-info">
                        <span class="p-avatar" style="background:{c}">{cp['code']}</span>
                        <div>
                            <div class="p-title">{cp['name']}</div>
                            <div class="p-sub">NBA Cup 參賽玩家</div>
                        </div>
                    </div>
                </td>
                <td><div class="pills-wrap" style="min-width:220px">{"".join(t_chips)}</div></td>
                <td><b>{cp['wins']}</b> 勝 <b>{cp['losses']}</b> 敗</td>
                <td>{cp['win_pct']:.1f}%</td>
                <td class="money-col {d_cls}">{d_sign}NT$ {cp['direct_money']:,}</td>
                <td class="money-col {s_cls}">{s_sign}NT$ {cp['com_share']:,}</td>
                {champ_td_html}
                <td class="money-col {f_cls}" style="font-size:1.15rem">{f_sign}NT$ {cp['final_money']:,}</td>
            </tr>
            """
        )

    # 加上 COM 總帳列
    com_cls = "pos-txt" if com_total_val > 0 else ("neg-txt" if com_total_val < 0 else "muted-txt")
    cup_table_rows_html.append(
        f"""
        <tr style="background:#f8fafc;border-top:2px solid #cbd5e1">
            <td class="rk-col">🤖</td>
            <td>
                <div class="p-info">
                    <span class="p-avatar" style="background:#475569">COM</span>
                    <div>
                        <div class="p-title">COM 電腦隊伍總帳</div>
                        <div class="p-sub">其餘 24 支未選球隊（總輸贏 ÷ 5 平分給玩家）</div>
                    </div>
                </div>
            </td>
            <td><span class="muted-txt" style="font-size:0.8rem">已排除 {cup_com['excluded_com_vs_com']} 場純 COM 對戰</span></td>
            <td><b>{cup_com['wins']}</b> 勝 <b>{cup_com['losses']}</b> 敗</td>
            <td>—</td>
            <td class="money-col {com_cls}">{com_total_sign}NT$ {com_total_val:,}</td>
            <td colspan="3" style="font-weight:700;color:#334155">
                ➔ 平分至 5 位玩家：每人 <span class="{ 'pos-txt' if cup_share_each > 0 else ('neg-txt' if cup_share_each < 0 else 'muted-txt') }">{cup_share_sign}NT$ {cup_share_each:,}</span>
            </td>
        </tr>
        """
    )

    # 冠軍彩金加碼賽 HTML 卡片
    champ_entry = cup_champ.get("entry_fee", 100)
    champ_pool = cup_champ.get("total_pool", 500)
    champ_settled = cup_champ.get("is_settled", False)
    if champ_settled and cup_champ.get("champion_team"):
        champ_status_pill = (
            f'<span class="date-pill" style="background:#dcfce7;border-color:#86efac;color:#166534">'
            f'🏆 冠軍出爐：{cup_champ["champion_team_zh"]} ｜ '
            f'{"、".join(cup_champ["winner_names"])} 平分 NT$ {champ_pool:,}'
            f'</span>'
        )
    else:
        champ_status_pill = (
            f'<span class="date-pill" style="background:#fef3c7;border-color:#fde68a;color:#92400e">'
            f'⏳ 待冠軍出爐（總彩池 NT$ {champ_pool:,}）'
            f'</span>'
        )

    champ_player_cards = []
    for cp in cup_standings:
        c = owner_colors.get(cp["code"], "#2563eb")
        t_logos = "".join(
            f'<span class="team-pill" style="padding:2px 7px;font-size:0.75rem">'
            f'<img src="{logo_url(t_en)}" alt="{tr["name_zh"]}">{tr["name_zh"]}'
            f'</span>'
            for t_en, tr in cp["team_records"].items()
        )
        if champ_settled:
            if cp.get("champion_won"):
                net_c = cp["champion_money"]
                st_html = f'<div class="pos-txt" style="font-weight:800;font-size:0.86rem">👑 猜中冠軍 +NT$ {net_c:,}</div><div class="muted-txt" style="font-size:0.72rem">分得 ${cup_champ["payout_each"]:,} - 本金 ${champ_entry}</div>'
                card_bd = "border-color:#22c55e;background:#f0fdf4;"
            else:
                st_html = f'<div class="neg-txt" style="font-weight:800;font-size:0.86rem">❌ 未中 -NT$ {champ_entry:,}</div><div class="muted-txt" style="font-size:0.72rem">本金歸入彩池</div>'
                card_bd = "border-color:#fecaca;background:#fff5f5;"
        else:
            st_html = f'<div style="font-weight:700;font-size:0.84rem;color:#b45309">💵 已出資 NT$ {champ_entry:,}</div><div class="muted-txt" style="font-size:0.72rem">等待冠軍隊出爐</div>'
            card_bd = ""

        champ_player_cards.append(
            f"""
            <div class="champ-player-item" style="{card_bd}">
                <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
                    <span class="p-avatar" style="background:{c};width:26px;height:26px;font-size:0.76rem">{cp['code']}</span>
                    <strong style="font-size:0.9rem">{cp['name']}</strong>
                </div>
                <div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px">{t_logos}</div>
                {st_html}
            </div>
            """
        )

    champion_bet_box_html = f"""
    <div class="champ-bet-box">
        <div class="card-head" style="margin-bottom:12px">
            <div>
                <div class="card-title" style="font-size:1.02rem;color:#92400e">👑 【新賭注】NBA Cup 冠軍彩金加碼賽（總彩池 NT$ {champ_pool:,}）</div>
                <div class="card-subtitle">
                    規則：原 NBA Cup 5 位玩家每人出 <b>NT$ {champ_entry}</b> 做彩金（共 <b>NT$ {champ_pool:,}</b>），旗下隊伍奪得 NBA Cup 總冠軍者平分總彩金！
                </div>
            </div>
            {champ_status_pill}
        </div>
        <div class="champ-players-grid">
            {"".join(champ_player_cards)}
        </div>
    </div>
    """

    cup_game_cards_html = []
    for cg in cup_games:
        aw_win = cg["away_score"] > cg["home_score"]
        hm_win = cg["home_score"] > cg["away_score"]
        aw_is_com = cg["away_owners_str"] == "COM"
        hm_is_com = cg["home_owners_str"] == "COM"
        aw_badge_style = "background:#e2e8f0;color:#475569" if aw_is_com else "background:#dbeafe;color:#1d4ed8"
        hm_badge_style = "background:#e2e8f0;color:#475569" if hm_is_com else "background:#dbeafe;color:#1d4ed8"

        badges_html = []
        for pname, pamt in cg["player_deltas"]:
            if pamt >= 0:
                badges_html.append(f'<span class="badge-pos">{pname} +${pamt}</span>')
            else:
                badges_html.append(f'<span class="badge-neg">{pname} -${abs(pamt)}</span>')
        if cg["com_money_change"] != 0:
            c_amt = cg["com_money_change"]
            if c_amt > 0:
                badges_html.append(f'<span class="badge-pos" style="background:#e2e8f0;color:#334155">🤖 COM +${c_amt}</span>')
            else:
                badges_html.append(f'<span class="badge-neg" style="background:#e2e8f0;color:#475569">🤖 COM -${abs(c_amt)}</span>')

        cup_game_cards_html.append(
            f"""
            <div class="match-card" style="border-left:4px solid #f59e0b">
                <div class="m-head">
                    <span>🏆 NBA Cup · 台灣 {cg['tw_date']}（美東 {cg['us_date']}）</span>
                    <span>分差 {cg['point_diff']} 分 × ${cup_bet} = ${cg['unit_amount_ntd']}/人</span>
                </div>
                <div class="m-body">
                    <div class="m-team {'win' if aw_win else ''}">
                        <img src="{logo_url(cg['away_team_en'])}" alt="{cg['away_team_zh']}">
                        <div class="m-meta">
                            <div class="m-tname">{cg['away_team_zh']} <small>{cg['away_team_en']}</small></div>
                            <span class="m-owner" style="{aw_badge_style}">{cg['away_owners_str']}</span>
                        </div>
                        <div class="m-score">{cg['away_score']}</div>
                    </div>
                    <div class="m-vs">VS</div>
                    <div class="m-team right {'win' if hm_win else ''}">
                        <div class="m-score">{cg['home_score']}</div>
                        <div class="m-meta right">
                            <div class="m-tname"><small>{cg['home_team_en']}</small> {cg['home_team_zh']}</div>
                            <span class="m-owner" style="{hm_badge_style}">{cg['home_owners_str']}</span>
                        </div>
                        <img src="{logo_url(cg['home_team_en'])}" alt="{cg['home_team_zh']}">
                    </div>
                </div>
                <div class="g-foot">
                    <span>🏆 <b>{cg['winner_team_zh']}</b> ({cg['winner_owners_str']}) 贏 <b>{cg['point_diff']}</b> 分</span>
                    <div class="g-badges">{"".join(badges_html)}</div>
                </div>
            </div>
            """
        )

    html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>NBA 2026-27 Analytics · 賽季分隊戰報與獎金儀表板</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
    <style>
        :root {{
            --bg-outer: #e2e8f0;
            --bg-app: #f8fafc;
            --bg-card: #ffffff;
            --border: #e2e8f0;
            --text-main: #0f172a;
            --text-sub: #64748b;
            --primary: #2563eb;
            --primary-soft: #dbeafe;
            --pos: #10b981;
            --pos-soft: #dcfce7;
            --neg: #ef4444;
            --neg-soft: #fee2e2;
            --purple: #8b5cf6;
            --purple-soft: #f3e8ff;
            --amber: #f59e0b;
            --amber-soft: #fef3c7;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: "Inter", "Microsoft JhengHei", "PingFang TC", -apple-system, sans-serif;
            background: var(--bg-outer);
            color: var(--text-main);
            min-height: 100vh;
            padding: 20px;
        }}
        .app-window {{
            max-width: 1440px;
            margin: 0 auto;
            background: var(--bg-app);
            border-radius: 20px;
            box-shadow: 0 20px 50px rgba(15, 23, 42, 0.12), 0 0 0 1px rgba(15, 23, 42, 0.05);
            display: flex;
            min-height: calc(100vh - 40px);
            overflow: hidden;
        }}
        .sidebar {{
            width: 240px;
            background: var(--bg-card);
            border-right: 1px solid var(--border);
            display: flex;
            flex-direction: column;
            padding: 24px 16px;
            flex-shrink: 0;
        }}
        .brand {{
            display: flex;
            align-items: center;
            gap: 12px;
            padding: 0 10px 24px;
            font-weight: 800;
            font-size: 1.2rem;
            color: var(--text-main);
        }}
        .brand-icon {{
            width: 36px;
            height: 36px;
            border-radius: 10px;
            background: var(--primary);
            color: #fff;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1.2rem;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.3);
        }}
        .nav-list {{
            display: flex;
            flex-direction: column;
            gap: 6px;
            flex: 1;
        }}
        .nav-item {{
            display: flex;
            align-items: center;
            gap: 12px;
            padding: 11px 14px;
            border-radius: 10px;
            color: var(--text-sub);
            text-decoration: none;
            font-size: 0.92rem;
            font-weight: 600;
            transition: all 0.15s;
            cursor: pointer;
        }}
        .nav-item:hover {{
            background: #f1f5f9;
            color: var(--text-main);
        }}
        .nav-item.active {{
            background: var(--primary);
            color: #ffffff;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.25);
        }}
        .promo-box {{
            background: #eff6ff;
            border: 1px solid #bfdbfe;
            border-radius: 14px;
            padding: 16px;
            margin: 16px 0;
        }}
        .promo-title {{
            font-weight: 700;
            font-size: 0.9rem;
            color: #1e3a8a;
            margin-bottom: 4px;
        }}
        .promo-sub {{
            font-size: 0.78rem;
            color: #3b82f6;
            margin-bottom: 12px;
            line-height: 1.4;
        }}
        .promo-btn {{
            display: block;
            text-align: center;
            background: var(--primary);
            color: #fff;
            text-decoration: none;
            font-size: 0.82rem;
            font-weight: 700;
            padding: 8px 12px;
            border-radius: 8px;
            transition: opacity 0.15s;
        }}
        .promo-btn:hover {{ opacity: 0.92; }}
        .user-profile {{
            display: flex;
            align-items: center;
            gap: 10px;
            padding-top: 14px;
            border-top: 1px solid var(--border);
        }}
        .user-avatar {{
            width: 38px;
            height: 38px;
            border-radius: 50%;
            background: linear-gradient(135deg, #2563eb, #7c3aed);
            color: #fff;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            font-size: 0.9rem;
        }}
        .user-meta .u-name {{ font-size: 0.88rem; font-weight: 700; }}
        .user-meta .u-role {{ font-size: 0.75rem; color: var(--text-sub); }}

        .main-area {{
            flex: 1;
            display: flex;
            flex-direction: column;
            min-width: 0;
        }}
        .topbar {{
            background: var(--bg-card);
            border-bottom: 1px solid var(--border);
            padding: 18px 28px;
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 16px;
        }}
        .topbar-title h1 {{
            font-size: 1.35rem;
            font-weight: 800;
            color: var(--text-main);
        }}
        .topbar-title p {{
            font-size: 0.84rem;
            color: var(--text-sub);
            margin-top: 2px;
        }}
        .topbar-actions {{
            display: flex;
            align-items: center;
            gap: 14px;
        }}
        .search-box {{
            position: relative;
            width: 260px;
        }}
        .search-box input {{
            width: 100%;
            padding: 9px 14px 9px 34px;
            border: 1px solid var(--border);
            border-radius: 10px;
            background: #f8fafc;
            font-size: 0.86rem;
            color: var(--text-main);
            outline: none;
            transition: border-color 0.15s;
        }}
        .search-box input:focus {{
            border-color: var(--primary);
            background: #fff;
        }}
        .search-box::before {{
            content: "🔍";
            position: absolute;
            left: 11px;
            top: 50%;
            transform: translateY(-50%);
            font-size: 0.82rem;
            opacity: 0.6;
        }}
        .date-pill {{
            background: #f1f5f9;
            border: 1px solid var(--border);
            padding: 7px 12px;
            border-radius: 10px;
            font-size: 0.82rem;
            font-weight: 600;
            color: var(--text-sub);
        }}

        .content {{
            padding: 24px 28px 48px;
            display: flex;
            flex-direction: column;
            gap: 22px;
        }}

        .kpi-row {{
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 18px;
        }}
        .kpi-card {{
            background: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 20px;
            display: flex;
            align-items: flex-start;
            gap: 16px;
            box-shadow: 0 2px 6px rgba(15, 23, 42, 0.03);
            position: relative;
        }}
        .kpi-icon {{
            width: 48px;
            height: 48px;
            border-radius: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1.35rem;
            flex-shrink: 0;
        }}
        .kpi-icon.blue {{ background: var(--primary-soft); color: var(--primary); }}
        .kpi-icon.green {{ background: var(--pos-soft); color: var(--pos); }}
        .kpi-icon.purple {{ background: var(--purple-soft); color: var(--purple); }}
        .kpi-icon.amber {{ background: var(--amber-soft); color: var(--amber); }}
        .kpi-body {{ flex: 1; min-width: 0; }}
        .kpi-label {{
            font-size: 0.82rem;
            font-weight: 600;
            color: var(--text-sub);
        }}
        .kpi-val {{
            font-size: 1.55rem;
            font-weight: 800;
            color: var(--text-main);
            margin: 4px 0 6px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }}
        .kpi-trend {{
            font-size: 0.78rem;
            font-weight: 600;
            color: var(--pos);
        }}
        .kpi-dots {{
            color: #94a3b8;
            font-weight: 800;
            font-size: 1rem;
        }}

        .charts-row-main {{
            display: grid;
            grid-template-columns: 2fr 1fr;
            gap: 18px;
        }}
        .card {{
            background: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 20px 22px;
            box-shadow: 0 2px 6px rgba(15, 23, 42, 0.03);
        }}
        .card-head {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 12px;
            margin-bottom: 16px;
        }}
        .card-title {{
            font-size: 1.02rem;
            font-weight: 800;
            color: var(--text-main);
        }}
        .card-subtitle {{
            font-size: 0.78rem;
            color: var(--text-sub);
            margin-top: 2px;
        }}
        .card-select {{
            border: 1px solid var(--border);
            background: #f8fafc;
            color: var(--text-main);
            padding: 6px 10px;
            border-radius: 8px;
            font-size: 0.8rem;
            font-weight: 600;
            outline: none;
            cursor: pointer;
        }}
        .chart-box {{
            position: relative;
            height: 260px;
            width: 100%;
        }}

        .donut-wrap {{
            display: flex;
            align-items: center;
            gap: 18px;
            height: 260px;
        }}
        .donut-canvas-box {{
            position: relative;
            width: 175px;
            height: 175px;
            flex-shrink: 0;
            margin: 0 auto;
        }}
        .donut-center {{
            position: absolute;
            inset: 0;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            pointer-events: none;
        }}
        .donut-center small {{
            font-size: 0.75rem;
            color: var(--text-sub);
            font-weight: 600;
        }}
        .donut-center b {{
            font-size: 1.15rem;
            font-weight: 800;
            color: var(--text-main);
        }}
        .donut-legend {{
            flex: 1;
            display: flex;
            flex-direction: column;
            gap: 10px;
        }}
        .legend-item {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 0.84rem;
        }}
        .legend-left {{
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .legend-dot {{
            width: 9px;
            height: 9px;
            border-radius: 50%;
            flex-shrink: 0;
        }}
        .legend-name {{
            color: var(--text-sub);
            font-weight: 600;
        }}
        .legend-right b {{
            color: var(--text-main);
            margin-right: 4px;
        }}

        .charts-row-sub {{
            display: grid;
            grid-template-columns: 1fr 1fr 1fr;
            gap: 18px;
        }}
        .bar-box {{
            position: relative;
            height: 175px;
            width: 100%;
        }}
        .np-breakdown {{
            display: grid;
            grid-template-columns: repeat(6, 1fr);
            gap: 4px;
            margin-top: 8px;
            padding-top: 8px;
            border-top: 1px dashed var(--border);
            text-align: center;
        }}
        .np-item {{
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 1px;
        }}
        .np-name {{
            font-size: 0.72rem;
            font-weight: 800;
            color: var(--text-main);
        }}
        .np-total {{
            font-size: 0.82rem;
            font-weight: 800;
        }}
        .np-sub {{
            font-size: 0.66rem;
            color: var(--text-sub);
            line-height: 1.25;
            white-space: nowrap;
        }}
        .device-list {{
            display: flex;
            flex-direction: column;
            gap: 13px;
            margin-top: 6px;
        }}
        .device-row {{
            display: flex;
            align-items: center;
            gap: 12px;
        }}
        .device-icon {{
            width: 32px;
            height: 32px;
            border-radius: 8px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            font-size: 0.84rem;
            flex-shrink: 0;
        }}
        .device-body {{ flex: 1; }}
        .device-top {{
            display: flex;
            justify-content: space-between;
            font-size: 0.82rem;
            margin-bottom: 5px;
        }}
        .device-name {{ font-weight: 700; color: var(--text-main); }}
        .device-name small {{ color: var(--text-sub); font-weight: 500; }}
        .device-pct {{ font-weight: 700; color: var(--text-sub); }}
        .device-track {{
            height: 7px;
            background: #e2e8f0;
            border-radius: 999px;
            overflow: hidden;
        }}
        .device-fill {{
            height: 100%;
            border-radius: 999px;
        }}

        .tp-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 0.84rem;
        }}
        .tp-table th {{
            text-align: left;
            padding: 8px 10px;
            background: #f8fafc;
            color: var(--text-sub);
            font-size: 0.76rem;
            font-weight: 700;
            border-bottom: 1px solid var(--border);
        }}
        .tp-table td {{
            padding: 8px 10px;
            border-bottom: 1px solid #f1f5f9;
        }}
        .tp-team {{
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .tp-team img {{ width: 22px; height: 22px; object-fit: contain; }}
        .tp-name {{ font-weight: 700; color: var(--text-main); line-height: 1.2; }}
        .tp-owner {{ font-size: 0.7rem; color: var(--text-sub); }}
        .tp-wl {{ font-weight: 600; color: var(--text-sub); white-space: nowrap; }}
        .tp-growth {{ font-weight: 800; text-align: right; white-space: nowrap; }}
        .growth-pos, .pos-txt {{ color: var(--pos); }}
        .growth-neg, .neg-txt {{ color: var(--neg); }}
        .muted-txt {{ color: var(--text-sub); }}

        .table-scroll {{ overflow-x: auto; }}
        .full-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 0.88rem;
        }}
        .full-table th {{
            text-align: left;
            padding: 12px 14px;
            background: #f8fafc;
            color: var(--text-sub);
            font-size: 0.78rem;
            font-weight: 700;
            border-bottom: 1px solid var(--border);
            white-space: nowrap;
        }}
        .full-table td {{
            padding: 13px 14px;
            border-bottom: 1px solid #f1f5f9;
        }}
        .full-table tr:hover td {{ background: #f8fafc; }}
        .rk-col {{ font-size: 1.15rem; font-weight: 800; width: 48px; text-align: center; }}
        .p-info {{ display: flex; align-items: center; gap: 10px; white-space: nowrap; }}
        .p-avatar {{
            width: 32px;
            height: 32px;
            border-radius: 8px;
            color: #fff;
            font-weight: 800;
            font-size: 0.86rem;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
        }}
        .p-avatar.xs {{ width: 22px; height: 22px; font-size: 0.72rem; border-radius: 6px; }}
        .p-title {{ font-weight: 800; color: var(--text-main); }}
        .p-sub {{ font-size: 0.74rem; color: var(--text-sub); }}
        .mini-pct {{ min-width: 100px; }}
        .mini-pct span {{ font-size: 0.8rem; font-weight: 700; }}
        .mini-bar {{ height: 6px; background: #e2e8f0; border-radius: 999px; margin-top: 4px; overflow: hidden; }}
        .mini-bar div {{ height: 100%; border-radius: 999px; }}
        .money-col {{ font-size: 1.05rem; font-weight: 800; white-space: nowrap; }}
        .pills-wrap {{ display: flex; flex-wrap: wrap; gap: 6px; min-width: 340px; }}
        .team-pill {{
            display: inline-flex;
            align-items: center;
            gap: 5px;
            background: #f8fafc;
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 4px 8px;
            font-size: 0.78rem;
            white-space: nowrap;
        }}
        .team-pill img {{ width: 17px; height: 17px; object-fit: contain; }}

        .tabs-bar {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
            margin-bottom: 16px;
        }}
        .tab-btn {{
            border: 1px solid var(--border);
            background: #f8fafc;
            color: var(--text-sub);
            padding: 6px 13px;
            border-radius: 8px;
            font-size: 0.82rem;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.15s;
        }}
        .tab-btn:hover {{ border-color: var(--primary); color: var(--primary); }}
        .tab-btn.active {{
            background: var(--primary);
            color: #fff;
            border-color: var(--primary);
        }}
        .matches-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
            gap: 16px;
        }}
        .match-card {{
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 14px 16px;
            background: #ffffff;
            display: flex;
            flex-direction: column;
            gap: 10px;
            transition: box-shadow 0.15s, transform 0.15s;
        }}
        .match-card:hover {{
            transform: translateY(-2px);
            box-shadow: 0 8px 20px rgba(15, 23, 42, 0.06);
        }}
        .m-head {{
            display: flex;
            justify-content: space-between;
            font-size: 0.76rem;
            color: var(--text-sub);
            font-weight: 600;
        }}
        .m-body {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
        }}
        .m-team {{
            display: flex;
            align-items: center;
            gap: 9px;
            flex: 1;
            padding: 8px 10px;
            border-radius: 10px;
            background: #f8fafc;
            border: 1px solid transparent;
        }}
        .m-team.right {{ justify-content: flex-end; }}
        .m-team.win {{
            background: #f0fdf4;
            border-color: #bbf7d0;
        }}
        .m-team img {{ width: 36px; height: 36px; object-fit: contain; flex-shrink: 0; }}
        .m-meta {{ display: flex; flex-direction: column; gap: 3px; }}
        .m-meta.right {{ align-items: flex-end; text-align: right; }}
        .m-tname {{ font-weight: 800; font-size: 0.9rem; color: var(--text-main); }}
        .m-tname small {{ font-weight: 500; font-size: 0.72rem; color: var(--text-sub); }}
        .m-owner {{
            font-size: 0.7rem;
            font-weight: 700;
            padding: 1px 7px;
            border-radius: 999px;
            width: fit-content;
        }}
        .m-score {{ font-size: 1.35rem; font-weight: 800; margin-left: auto; color: var(--text-main); }}
        .m-team.right .m-score {{ margin-left: 0; margin-right: auto; }}
        .m-vs {{ font-size: 0.72rem; font-weight: 800; color: #94a3b8; }}
        .g-foot {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
            padding-top: 8px;
            border-top: 1px dashed var(--border);
            font-size: 0.8rem;
        }}
        .g-badges {{ display: flex; gap: 6px; }}
        .badge-pos {{
            background: var(--pos-soft);
            color: var(--pos);
            font-weight: 700;
            padding: 2px 8px;
            border-radius: 6px;
        }}
        .badge-neg {{
            background: var(--neg-soft);
            color: var(--neg);
            font-weight: 700;
            padding: 2px 8px;
            border-radius: 6px;
        }}

        .mx-table th, .mx-table td {{
            text-align: center;
            padding: 10px 8px;
            border: 1px solid var(--border);
        }}
        .mx-head {{ text-align: left !important; white-space: nowrap; background: #f8fafc; }}
        .mx-self {{ background: #f1f5f9; color: #94a3b8; }}
        .mx-pos {{ background: #f0fdf4; color: var(--pos); }}
        .mx-neg {{ background: #fef2f2; color: var(--neg); }}
        .mx-zero {{ color: #94a3b8; }}
        .mx-v {{ font-weight: 800; font-size: 0.92rem; }}
        .mx-s {{ font-size: 0.7rem; color: var(--text-sub); }}

        .roster-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
            gap: 18px;
        }}
        .r-card {{
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 16px;
            background: #fff;
        }}
        .r-head {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 12px;
            margin-bottom: 12px;
            border-bottom: 1px solid var(--border);
        }}
        .r-total {{ font-size: 1.05rem; font-weight: 800; }}
        .r-list {{ display: flex; flex-direction: column; gap: 8px; }}
        .r-item {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 8px 10px;
            border-radius: 10px;
            background: #f8fafc;
            border: 1px solid #f1f5f9;
        }}
        .r-left {{ display: flex; align-items: center; gap: 10px; }}
        .r-left img {{ width: 28px; height: 28px; object-fit: contain; }}
        .r-tname {{ font-weight: 700; font-size: 0.88rem; }}
        .r-tname small {{ color: var(--text-sub); font-weight: 400; font-size: 0.74rem; }}
        .r-conf {{ font-size: 0.68rem; font-weight: 700; padding: 1px 6px; border-radius: 4px; }}
        .r-conf.east {{ background: #dbeafe; color: #1d4ed8; }}
        .r-conf.west {{ background: #ffedd5; color: #c2410c; }}
        .r-right {{ text-align: right; font-size: 0.82rem; }}
        .r-wl {{ font-weight: 700; }}
        .r-money {{ font-weight: 800; font-size: 0.78rem; }}

        @media (max-width: 1180px) {{
            .kpi-row {{ grid-template-columns: repeat(2, 1fr); }}
            .charts-row-main, .charts-row-sub {{ grid-template-columns: 1fr; }}
        }}
        @media (max-width: 860px) {{
            body {{ padding: 0; }}
            .app-window {{ border-radius: 0; flex-direction: column; }}
            .sidebar {{ width: 100%; border-right: none; border-bottom: 1px solid var(--border); padding: 16px; }}
            .nav-list {{ flex-direction: row; overflow-x: auto; padding-bottom: 4px; }}
            .nav-item {{ white-space: nowrap; }}
            .promo-box, .user-profile {{ display: none; }}
            .kpi-row {{ grid-template-columns: 1fr; }}
        }}

        /* 冠軍彩金加碼賽卡片 */
        .champ-bet-box {{
            background: linear-gradient(135deg, #fffbeb 0%, #fef3c7 100%);
            border: 1.5px solid #f59e0b;
            border-radius: 14px;
            padding: 16px 18px;
            margin-bottom: 18px;
        }}
        .champ-players-grid {{
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 10px;
        }}
        .champ-player-item {{
            background: rgba(255, 255, 255, 0.88);
            border: 1px solid #fde68a;
            border-radius: 10px;
            padding: 10px 12px;
        }}
        @media (max-width: 1100px) {{
            .champ-players-grid {{ grid-template-columns: repeat(2, 1fr); }}
        }}
        @media (max-width: 600px) {{
            .champ-players-grid {{ grid-template-columns: 1fr; }}
        }}

        /* 天空飄落籃球與小金盃動畫 */
        #sky-drop-layer {{
            position: fixed;
            inset: 0;
            pointer-events: none;
            overflow: hidden;
            z-index: 9999;
        }}
        .sky-drop-item {{
            position: fixed;
            top: -48px;
            user-select: none;
            pointer-events: none;
            will-change: transform, opacity;
            filter: drop-shadow(0 3px 6px rgba(15, 23, 42, 0.18));
            animation: skyFall var(--dur, 7s) linear forwards;
        }}
        @keyframes skyFall {{
            0% {{
                transform: translate3d(0, 0, 0) rotate(0deg) scale(0.95);
                opacity: 0;
            }}
            10% {{
                opacity: var(--max-op, 0.85);
            }}
            50% {{
                transform: translate3d(var(--sway, 24px), 55vh, 0) rotate(var(--rot-mid, 180deg)) scale(1);
            }}
            88% {{
                opacity: var(--max-op, 0.85);
            }}
            100% {{
                transform: translate3d(calc(var(--sway, 24px) * -0.6), 112vh, 0) rotate(var(--rot-end, 360deg)) scale(0.9);
                opacity: 0;
            }}
        }}
        #sky-toggle-btn {{
            position: fixed;
            right: 18px;
            bottom: 18px;
            z-index: 10000;
            background: rgba(15, 23, 42, 0.84);
            color: #fff;
            border: 1px solid rgba(255, 255, 255, 0.2);
            border-radius: 999px;
            padding: 8px 14px;
            font-size: 0.8rem;
            font-weight: 700;
            cursor: pointer;
            backdrop-filter: blur(6px);
            box-shadow: 0 6px 18px rgba(15, 23, 42, 0.22);
            transition: transform 0.15s ease, background 0.15s ease;
        }}
        #sky-toggle-btn:hover {{
            transform: translateY(-2px);
            background: rgba(30, 41, 59, 0.95);
        }}
    </style>
</head>
<body>
    <div id="sky-drop-layer" aria-hidden="true"></div>
    <button id="sky-toggle-btn" type="button" title="切換籃球與小金盃飄落動畫">🏀🏆 飄落特效：開</button>
    <div class="app-window">
        <aside class="sidebar">
            <div class="brand">
                <div class="brand-icon">🏀</div>
                <span>NBA 2026-27</span>
            </div>
            <nav class="nav-list">
                <a class="nav-item active" onclick="scrollToSec('sec-analytics', this)">📊 數據總覽 Analytics</a>
                <a class="nav-item" onclick="scrollToSec('sec-nbacup', this)" style="color:#d97706">🏆 NBA Cup 錦標賽</a>
                <a class="nav-item" onclick="scrollToSec('sec-standings', this)">🥇 季賽排行榜 Standings</a>
                <a class="nav-item" onclick="scrollToSec('sec-matchups', this)">🔥 每日對戰 Matchups</a>
                <a class="nav-item" onclick="scrollToSec('sec-matrix', this)">🤝 對戰損益矩陣 Matrix</a>
                <a class="nav-item" onclick="scrollToSec('sec-teams', this)">📋 30支球隊分隊 Teams</a>
            </nav>
            <div class="promo-box">
                <div class="promo-title">💵 賽季計價規則</div>
                <div class="promo-sub">每 1 分差 = NT$ {bet_per_point} 元<br>內戰計 1勝1敗、金額 0 元</div>
                <a class="promo-btn" href="{public_url}" target="_blank">🌐 線上公開固定網址</a>
            </div>
            <div class="user-profile">
                <div class="user-avatar">NBA</div>
                <div class="user-meta">
                    <div class="u-name">6 人分隊聯盟</div>
                    <div class="u-role">一人 5 隊 · 共 30 隊</div>
                </div>
            </div>
        </aside>

        <div class="main-area">
            <header class="topbar">
                <div class="topbar-title">
                    <h1>Analytics · NBA 2026-27 分隊獎金與數據分析</h1>
                    <p>統計期間：2026-10-21（開季）至 {tw_date_str} ｜ 最後更新：{now_str}（台灣時間）</p>
                </div>
                <div class="topbar-actions">
                    <div class="search-box">
                        <input type="text" id="searchInput" placeholder="搜尋球隊、玩家或日期..." oninput="searchMatches(this.value)">
                    </div>
                    <div class="date-pill">📅 截止日：{tw_date_str}</div>
                </div>
            </header>

            <main class="content" id="sec-analytics">
                <!-- 第一排：4 張 KPI 卡片 -->
                <div class="kpi-row">
                    <div class="kpi-card">
                        <div class="kpi-icon blue">💲</div>
                        <div class="kpi-body">
                            <div class="kpi-label">目前賞金領先王 (Top Leader)</div>
                            <div class="kpi-val">{top_combined['name']} <span style="color:{top_tot_color};font-weight:800">({top_tot_sign}${top_combined['total_money']:,})</span></div>
                            <div style="font-size:0.75rem;color:var(--text-sub);font-weight:600;margin-bottom:2px">季賽 {top_reg_sign}${top_combined['reg_money']:,} ｜ Cup {top_cup_sign}${top_combined['cup_money']:,}</div>
                            <div class="kpi-trend">↑ {top_combined['wins']}勝 {top_combined['losses']}敗 · 淨勝 +{top_combined['net_points']} 分</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon green">👥</div>
                        <div class="kpi-body">
                            <div class="kpi-label">總流通獎金池 (Total Prize Pool)</div>
                            <div class="kpi-val">NT$ {total_money_pool:,}</div>
                            <div class="kpi-trend">↑ 累計 {total_games_count} 場例行賽完賽</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon purple">📈</div>
                        <div class="kpi-body">
                            <div class="kpi-label">最高勝率玩家 (Best Win Rate)</div>
                            <div class="kpi-val">{best_winrate_player['win_pct']:.1f}%</div>
                            <div class="kpi-trend">↑ {best_winrate_player['name']} ({best_winrate_player['wins']}勝 {best_winrate_player['losses']}敗)</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon amber">⚡</div>
                        <div class="kpi-body">
                            <div class="kpi-label">單場最高賞金 (Max Single Game)</div>
                            <div class="kpi-val">{max_game_val}</div>
                            <div class="kpi-trend">{max_game_sub}</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>
                </div>

                <!-- 第二排：折線走勢圖 (左 2/3) + 環狀勝場佔比圖 (右 1/3) -->
                <div class="charts-row-main">
                    <div class="card">
                        <div class="card-head">
                            <div>
                                <div class="card-title">每日累計獎金走勢分析 (Cumulative Prize Trend)</div>
                                <div class="card-subtitle">追蹤開季至今每日各玩家累計台幣淨損益變化（季賽 + NBA Cup 總和）</div>
                            </div>
                            <select class="card-select" id="linePlayerSelect" onchange="updateLineChart(this.value)">
                                {"".join(player_select_options)}
                            </select>
                        </div>
                        <div class="chart-box">
                            <canvas id="trendLineChart"></canvas>
                        </div>
                    </div>

                    <div class="card">
                        <div class="card-head">
                            <div>
                                <div class="card-title">各玩家勝場佔比 (Wins Share)</div>
                                <div class="card-subtitle">6 位玩家旗下球隊總勝場數分佈</div>
                            </div>
                        </div>
                        <div class="donut-wrap">
                            <div class="donut-canvas-box">
                                <canvas id="winsDonutChart"></canvas>
                                <div class="donut-center">
                                    <small>總完賽</small>
                                    <b>{total_games_count} 場</b>
                                </div>
                            </div>
                            <div class="donut-legend">
                                {"".join(donut_legend_html)}
                            </div>
                        </div>
                    </div>
                </div>

                <!-- 第三排：直條圖 (左) + 玩家勝率進度條 (中) + 最佳表現球隊榜 (右) -->
                <div class="charts-row-sub">
                    <div class="card">
                        <div class="card-head">
                            <div>
                                <div class="card-title">各玩家累計淨損益 (Net Profit)</div>
                                <div class="card-subtitle">季賽 + NBA Cup 總和（下方小字顯示季賽與 Cup 個別金額）</div>
                            </div>
                        </div>
                        <div class="bar-box">
                            <canvas id="profitBarChart"></canvas>
                        </div>
                        <div class="np-breakdown">
                            {"".join(bar_breakdown_items_html)}
                        </div>
                    </div>

                    <div class="card">
                        <div class="card-head">
                            <div>
                                <div class="card-title">各玩家勝率排行 (Win Rate by Player)</div>
                                <div class="card-subtitle">依旗下 5 支球隊綜合勝率排序</div>
                            </div>
                        </div>
                        <div class="device-list">
                            {"".join(winrate_bars_html)}
                        </div>
                    </div>

                    <div class="card">
                        <div class="card-head">
                            <div>
                                <div class="card-title">最佳表現球隊 (Top Performing Teams)</div>
                                <div class="card-subtitle">為主人賺進最多獎金的前 6 名球隊</div>
                            </div>
                        </div>
                        <table class="tp-table">
                            <thead>
                                <tr>
                                    <th>球隊 (所屬玩家)</th>
                                    <th>戰績</th>
                                    <th style="text-align:right">貢獻獎金</th>
                                </tr>
                            </thead>
                            <tbody>
                                {"".join(top_teams_rows_html)}
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- NBA Cup 5人特別賽專區 -->
                <div class="card" id="sec-nbacup" style="border:2px solid #f59e0b;background:linear-gradient(180deg, #fffbeb 0%, #ffffff 120px)">
                    <div class="card-head">
                        <div>
                            <div class="card-title" style="font-size:1.18rem;color:#b45309">🏆 【NBA Cup 季中錦標賽 · 5人特別賽】戰績與 COM 平分結算</div>
                            <div class="card-subtitle">
                                5位玩家一人2隊（FISHER: 76人/雷霆 ｜ DUNCAN: 馬刺/活塞 ｜ CHRIS: 火箭/塞爾提克 ｜ ERIC: 火箭/馬刺 ｜ MATT: 馬刺/塞爾提克），其餘隊伍為 COM；COM 總輸贏平分至 5 位玩家身上
                            </div>
                        </div>
                        <span class="date-pill" style="background:#fef3c7;border-color:#fde68a;color:#92400e">
                            🤖 COM 累計：{com_total_sign}NT$ {com_total_val:,}（每人平分 {cup_share_sign}${cup_share_each:,}）
                        </span>
                    </div>

                    {champion_bet_box_html}

                    <div class="table-scroll" style="margin-bottom:18px">
                        <table class="full-table">
                            <thead>
                                <tr>
                                    <th>名次</th>
                                    <th>玩家</th>
                                    <th>所選 2 支球隊（NBA Cup 戰績 / 貢獻）</th>
                                    <th>累計戰績</th>
                                    <th>勝率</th>
                                    <th>個人直接輸贏</th>
                                    <th>平分 COM (÷5)</th>
                                    <th>冠軍彩金</th>
                                    <th>最終實拿總損益</th>
                                </tr>
                            </thead>
                            <tbody>
                                {"".join(cup_table_rows_html)}
                            </tbody>
                        </table>
                    </div>

                    <div class="card-head" style="margin-top:8px;margin-bottom:12px">
                        <div>
                            <div class="card-title" style="font-size:0.96rem">🔥 NBA Cup 玩家參與場次明細（共 {len(cup_games)} 場，已排除純 COM 對戰 {cup_com['excluded_com_vs_com']} 場）</div>
                        </div>
                    </div>
                    <div class="matches-grid">
                        {"".join(cup_game_cards_html) if cup_game_cards_html else '<p class="muted-txt">目前尚無玩家球隊參與之已完賽 NBA Cup 賽事。</p>'}
                    </div>
                </div>

                <!-- 第四排：6 人完整排行榜與旗下 5 隊明細 -->
                <div class="card" id="sec-standings">
                    <div class="card-head">
                        <div>
                            <div class="card-title">🏆 賽季累計戰績 & 損益完整排行榜</div>
                            <div class="card-subtitle">包含每位玩家之勝敗場數、勝率、淨勝分差、累計金額與旗下 5 支球隊戰績</div>
                        </div>
                    </div>
                    <div class="table-scroll">
                        <table class="full-table">
                            <thead>
                                <tr>
                                    <th>名次</th>
                                    <th>玩家</th>
                                    <th>累計戰績</th>
                                    <th>勝率</th>
                                    <th>淨勝分差</th>
                                    <th>累計總損益</th>
                                    <th>旗下 5 支球隊表現（勝-敗 / 貢獻金額）</th>
                                </tr>
                            </thead>
                            <tbody>
                                {"".join(standings_table_html)}
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- 第五排：每日對戰比分明細 -->
                <div class="card" id="sec-matchups">
                    <div class="card-head">
                        <div>
                            <div class="card-title">🔥 每日對戰比分與獎金明細</div>
                            <div class="card-subtitle">點擊日期按鈕或使用右上角搜尋框可快速過濾比賽</div>
                        </div>
                    </div>
                    <div class="tabs-bar">
                        {"".join(date_btns_html)}
                    </div>
                    <div class="matches-grid" id="matchesGrid">
                        {"".join(game_cards_html)}
                    </div>
                </div>

                <!-- 第六排：6x6 對戰損益矩陣 -->
                <div class="card" id="sec-matrix">
                    <div class="card-head">
                        <div>
                            <div class="card-title">🤝 玩家 6x6 對戰損益矩陣</div>
                            <div class="card-subtitle">左列玩家 對戰 上方玩家 的累計淨輸贏金額與勝敗場數</div>
                        </div>
                    </div>
                    <div class="table-scroll">
                        <table class="full-table mx-table">
                            <thead>
                                <tr>
                                    <th>玩家 \\ 對手</th>
                                    {matrix_th}
                                </tr>
                            </thead>
                            <tbody>
                                {"".join(matrix_trs)}
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- 第七排：6 人分隊 & 30 支球隊卡片 -->
                <div class="card" id="sec-teams">
                    <div class="card-head">
                        <div>
                            <div class="card-title">📋 6 人分隊 & 30 支球隊完整卡片</div>
                            <div class="card-subtitle">一人 5 支球隊之東西區分佈、戰績與獎金貢獻</div>
                        </div>
                    </div>
                    <div class="roster-grid">
                        {"".join(roster_cards_html)}
                    </div>
                </div>
            </main>
        </div>
    </div>

    <script>
        const chartDates = {chart_dates_json};
        const allDatasets = {chart_datasets_json};
        const barLabels = {bar_labels_json};
        const barValues = {bar_values_json};
        const barRegValues = {bar_reg_values_json};
        const barCupValues = {bar_cup_values_json};
        const barColors = {bar_colors_json};
        const donutLabels = {donut_labels_json};
        const donutValues = {donut_values_json};
        const donutColors = {donut_colors_json};

        const lineCtx = document.getElementById('trendLineChart').getContext('2d');
        let lineChart = new Chart(lineCtx, {{
            type: 'line',
            data: {{
                labels: chartDates,
                datasets: allDatasets.map(d => ({{
                    label: d.label,
                    data: d.data,
                    regData: d.regData,
                    cupData: d.cupData,
                    borderColor: d.borderColor,
                    backgroundColor: d.backgroundColor,
                    borderWidth: 2.5,
                    pointRadius: 4,
                    pointHoverRadius: 6,
                    tension: 0.3,
                    fill: false
                }}))
            }},
            options: {{
                responsive: true,
                maintainAspectRatio: false,
                plugins: {{
                    legend: {{ position: 'top', labels: {{ boxWidth: 10, usePointStyle: true, font: {{ size: 11 }} }} }},
                    tooltip: {{
                        callbacks: {{
                            label: ctx => {{
                                const idx = ctx.dataIndex;
                                const tot = ctx.parsed.y;
                                const reg = ctx.dataset.regData ? ctx.dataset.regData[idx] : tot;
                                const cup = ctx.dataset.cupData ? ctx.dataset.cupData[idx] : 0;
                                const tSign = tot >= 0 ? '+' : '';
                                const rSign = reg >= 0 ? '+' : '';
                                const cSign = cup >= 0 ? '+' : '';
                                return `${{ctx.dataset.label}}: ${{tSign}}NT$ ${{tot}} (季賽 ${{rSign}}${{reg}} ｜ Cup ${{cSign}}${{cup}})`;
                            }}
                        }}
                    }}
                }},
                scales: {{
                    y: {{
                        grid: {{ color: '#f1f5f9' }},
                        ticks: {{ callback: v => (v >= 0 ? '+' : '') + '$' + v }}
                    }},
                    x: {{ grid: {{ display: false }} }}
                }}
            }}
        }});

        function updateLineChart(code) {{
            if (code === 'ALL') {{
                lineChart.data.datasets = allDatasets.map(d => ({{
                    label: d.label,
                    data: d.data,
                    regData: d.regData,
                    cupData: d.cupData,
                    borderColor: d.borderColor,
                    backgroundColor: d.backgroundColor,
                    borderWidth: 2.5,
                    pointRadius: 4,
                    tension: 0.3,
                    fill: false
                }}));
            }} else {{
                const target = allDatasets.find(d => d.code === code);
                if (target) {{
                    const grad = lineCtx.createLinearGradient(0, 0, 0, 240);
                    grad.addColorStop(0, target.borderColor + '44');
                    grad.addColorStop(1, target.borderColor + '02');
                    lineChart.data.datasets = [{{
                        label: target.label,
                        data: target.data,
                        regData: target.regData,
                        cupData: target.cupData,
                        borderColor: target.borderColor,
                        backgroundColor: grad,
                        borderWidth: 3,
                        pointRadius: 5,
                        pointBackgroundColor: '#fff',
                        pointBorderWidth: 2.5,
                        tension: 0.3,
                        fill: true
                    }}];
                }}
            }}
            lineChart.update();
        }}

        new Chart(document.getElementById('winsDonutChart'), {{
            type: 'doughnut',
            data: {{
                labels: donutLabels,
                datasets: [{{
                    data: donutValues,
                    backgroundColor: donutColors,
                    borderWidth: 2,
                    borderColor: '#ffffff',
                    hoverOffset: 4
                }}]
            }},
            options: {{
                responsive: true,
                maintainAspectRatio: false,
                cutout: '68%',
                plugins: {{
                    legend: {{ display: false }},
                    tooltip: {{
                        callbacks: {{
                            label: ctx => `${{ctx.label}}: ${{ctx.parsed}} 勝`
                        }}
                    }}
                }}
            }}
        }});

        new Chart(document.getElementById('profitBarChart'), {{
            type: 'bar',
            data: {{
                labels: barLabels,
                datasets: [{{
                    label: '季賽 + NBA Cup 總和 (NT$)',
                    data: barValues,
                    backgroundColor: barColors,
                    borderRadius: 6,
                    maxBarThickness: 28
                }}]
            }},
            options: {{
                responsive: true,
                maintainAspectRatio: false,
                plugins: {{
                    legend: {{ display: false }},
                    tooltip: {{
                        callbacks: {{
                            label: ctx => {{
                                const idx = ctx.dataIndex;
                                const tot = ctx.parsed.y;
                                const reg = barRegValues[idx];
                                const cup = barCupValues[idx];
                                const tSign = tot >= 0 ? '+' : '';
                                const rSign = reg >= 0 ? '+' : '';
                                const cSign = cup >= 0 ? '+' : '';
                                return [
                                    `總和: ${{tSign}}NT$ ${{tot}}`,
                                    `季賽: ${{rSign}}NT$ ${{reg}} ｜ NBA Cup: ${{cSign}}NT$ ${{cup}}`
                                ];
                            }}
                        }}
                    }}
                }},
                scales: {{
                    y: {{
                        grid: {{ color: '#f1f5f9' }},
                        ticks: {{ callback: v => (v >= 0 ? '+' : '') + '$' + v }}
                    }},
                    x: {{
                        display: false,
                        grid: {{ display: false }}
                    }}
                }}
            }}
        }});

        let currentDateFilter = '{default_date_filter}';
        function filterGames(dateStr, btn) {{
            currentDateFilter = dateStr;
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            applyMatchFilters();
        }}

        function searchMatches(q) {{
            applyMatchFilters();
        }}

        function applyMatchFilters() {{
            const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();
            document.querySelectorAll('.match-card').forEach(card => {{
                // 若有輸入搜尋關鍵字，可直接跨日期搜尋；若搜尋框為空則依目前選擇的日期顯示
                const dMatch = q ? true : (currentDateFilter === 'ALL' || card.getAttribute('data-date') === currentDateFilter);
                const sMatch = (!q || card.getAttribute('data-search').includes(q));
                card.style.display = (dMatch && sMatch) ? 'flex' : 'none';
            }});
        }}

        function scrollToSec(id, el) {{
            document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
            el.classList.add('active');
            const target = document.getElementById(id);
            if (target) target.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
        }}

        // 天空飄下多樣化籃球與小金盃動畫（精簡數量）
        (function initSkyDrop() {{
            const layer = document.getElementById('sky-drop-layer');
            const btn = document.getElementById('sky-toggle-btn');
            if (!layer || !btn) return;
            const ballThemes = [
                {{ c1: '#fb923c', c2: '#c2410c', seam: '#271206', star: false }}, // 經典橘
                {{ c1: '#4ade80', c2: '#15803d', seam: '#fef08a', star: true  }}, // 塞爾提克綠金
                {{ c1: '#fde047', c2: '#ca8a04', seam: '#78350f', star: true  }}, // 冠軍純金
                {{ c1: '#a855f7', c2: '#581c87', seam: '#fde047', star: false }}, // 紫金配色
                {{ c1: '#f87171', c2: '#991b1b', seam: '#0f172a', star: false }}, // 紅黑戰神
                {{ c1: '#38bdf8', c2: '#1d4ed8', seam: '#f8fafc', star: false }}, // 藍白海洋
                {{ c1: '#f472b6', c2: '#0891b2', seam: '#fdf2f8', star: true  }}, // 霓虹街頭
            ];
            let enabled = true;
            let timer = null;

            function makeBallHtml(sizePx) {{
                const t = ballThemes[Math.floor(Math.random() * ballThemes.length)];
                const uid = 'b' + Math.random().toString(36).slice(2, 8);
                const starMark = t.star
                    ? `<circle cx="16" cy="16" r="3.2" fill="${{t.seam}}" opacity="0.28"/>`
                    : '';
                return `<svg width="${{sizePx}}" height="${{sizePx}}" viewBox="0 0 32 32" style="display:block">
                    <defs>
                        <radialGradient id="${{uid}}" cx="35%" cy="30%" r="70%">
                            <stop offset="0%" stop-color="${{t.c1}}"/>
                            <stop offset="100%" stop-color="${{t.c2}}"/>
                        </radialGradient>
                    </defs>
                    <circle cx="16" cy="16" r="14.5" fill="url(#${{uid}})" stroke="${{t.seam}}" stroke-width="1.4"/>
                    <path d="M2 16 H30 M16 1.5 V30.5" stroke="${{t.seam}}" stroke-width="1.35" fill="none"/>
                    <path d="M6.2 5.2 C12.5 11.5, 12.5 20.5, 6.2 26.8" stroke="${{t.seam}}" stroke-width="1.35" fill="none"/>
                    <path d="M25.8 5.2 C19.5 11.5, 19.5 20.5, 25.8 26.8" stroke="${{t.seam}}" stroke-width="1.35" fill="none"/>
                    ${{starMark}}
                    <ellipse cx="11" cy="9.5" rx="4.2" ry="2.2" transform="rotate(-25 11 9.5)" fill="#ffffff" opacity="0.28"/>
                </svg>`;
            }}

            function spawnDrop() {{
                if (!enabled || document.hidden) return;
                if (layer.childElementCount >= 12) return;
                const el = document.createElement('span');
                el.className = 'sky-drop-item';
                const sizePx = Math.floor(Math.random() * 14 + 20); // 20px ~ 33px
                if (Math.random() < 0.65) {{
                    el.innerHTML = makeBallHtml(sizePx);
                }} else {{
                    el.textContent = '🏆';
                    el.style.fontSize = sizePx + 'px';
                }}
                const leftVw = (Math.random() * 96 + 2).toFixed(2);
                const durSec = (Math.random() * 4.5 + 6.0).toFixed(2); // 6s ~ 10.5s
                const swayPx = Math.floor((Math.random() - 0.5) * 70);
                const rotMid = Math.floor((Math.random() - 0.5) * 260);
                const rotEnd = rotMid + Math.floor((Math.random() - 0.5) * 260);
                const maxOp = (Math.random() * 0.25 + 0.68).toFixed(2);

                el.style.left = leftVw + 'vw';
                el.style.setProperty('--dur', durSec + 's');
                el.style.setProperty('--sway', swayPx + 'px');
                el.style.setProperty('--rot-mid', rotMid + 'deg');
                el.style.setProperty('--rot-end', rotEnd + 'deg');
                el.style.setProperty('--max-op', maxOp);

                el.addEventListener('animationend', () => el.remove());
                layer.appendChild(el);
            }}

            function start() {{
                for (let i = 0; i < 5; i++) {{
                    setTimeout(spawnDrop, i * 450);
                }}
                timer = setInterval(spawnDrop, 1400);
            }}

            btn.addEventListener('click', () => {{
                enabled = !enabled;
                if (enabled) {{
                    btn.textContent = '🏀🏆 飄落特效：開';
                    start();
                }} else {{
                    btn.textContent = '🏀🏆 飄落特效：關';
                    if (timer) clearInterval(timer);
                    timer = null;
                    layer.innerHTML = '';
                }}
            }});

            start();
        }})();
    </script>
</body>
</html>
"""
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

    return output_path


def publish_to_telegraph(
    conn: sqlite3.Connection, tw_date_str: str, config: dict
) -> Optional[str]:
    """
    免申請帳號、自動將完整戰報發布至 Telegraph (https://telegra.ph/)，
    產生一個 24 小時公開可連的線上網頁連結，讓群組成員在 Telegram 內直接點開瀏覽！
    """
    try:
        acc_resp = requests.post(
            "https://api.telegra.ph/createAccount",
            json={
                "short_name": "NBA2026Tracker",
                "author_name": "NBA 2026-27 分隊戰報中心",
            },
            timeout=10,
        ).json()
        if not acc_resp.get("ok"):
            return None
        access_token = acc_resp["result"]["access_token"]

        cur = conn.cursor()
        cur.execute("SELECT * FROM games WHERE tw_date = ? ORDER BY game_id", (tw_date_str,))
        day_games = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM games WHERE tw_date <= ? ORDER BY tw_date DESC, game_id DESC", (tw_date_str,))
        all_games = [dict(r) for r in cur.fetchall()]

        standings = get_standings(conn, up_to_tw_date=tw_date_str)
        team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str)
        teams_by_owner: Dict[str, List[dict]] = {}
        for t in team_rows:
            teams_by_owner.setdefault(t["owner_code"], []).append(t)

        bet_per_point = int(config.get("bet_per_point", 5))
        us_date_str = tw_date_to_us_date(tw_date_str)

        nodes = [
            {
                "tag": "p",
                "children": [
                    f"📅 統計日期：台灣時間 {tw_date_str}（對應美東賽程 {us_date_str}）｜ 計價：每 1 分差 = NT$ {bet_per_point}"
                ],
            },
            {"tag": "hr", "children": []},
            {"tag": "h3", "children": ["📊 賽季累計戰績 & 損益排行榜"]},
        ]

        for rank, p in enumerate(standings, 1):
            medal = "🥇" if rank == 1 else "🥈" if rank == 2 else "🥉" if rank == 3 else f"#{rank}"
            sign = "+" if p["net_money"] >= 0 else ""
            diff_sign = "+" if p["net_points"] >= 0 else ""
            nodes.append(
                {
                    "tag": "h4",
                    "children": [
                        f"{medal} {p['name']} ({p['code']}) ｜ 累計 {sign}NT$ {p['net_money']:,}"
                    ],
                }
            )
            t_list = teams_by_owner.get(p["code"], [])
            t_str = "、".join(
                f"{t['name_zh']}({t['wins']}勝{t['losses']}敗, {'+' if t['net_money']>=0 else ''}${t['net_money']})"
                for t in t_list
            )
            nodes.append(
                {
                    "tag": "p",
                    "children": [
                        f"戰績：{p['wins']}勝 {p['losses']}敗（勝率 {p['win_pct']:.1f}%）｜ 淨分差：{diff_sign}{p['net_points']} 分\n"
                        f"旗下球隊：{t_str}"
                    ],
                }
            )

        nodes.append({"tag": "hr", "children": []})
        nodes.append({"tag": "h3", "children": [f"🔥 本日對戰結果（{tw_date_str}，共 {len(day_games)} 場）"]})

        if not day_games:
            nodes.append({"tag": "p", "children": ["😴 本日無已完賽的 NBA 例行賽。"]})
        else:
            for idx, g in enumerate(day_games, 1):
                away_str = f"{g['away_team_zh']}({g['away_owner_name']})"
                home_str = f"{g['home_team_zh']}({g['home_owner_name']})"
                if g["is_civil_war"]:
                    res_str = f"🤝 內戰（{g['winner_owner_name']}）：{g['winner_team_zh']} 贏 {g['point_diff']} 分 ➔ 1勝1敗 / 0 元"
                else:
                    res_str = (
                        f"🏆 {g['winner_owner_name']}({g['winner_team_zh']}) 贏 {g['point_diff']} 分 ➔ "
                        f"{g['winner_owner_name']} +${g['amount_ntd']} ｜ {g['loser_owner_name']} -${g['amount_ntd']}"
                    )
                nodes.append(
                    {
                        "tag": "p",
                        "children": [
                            {"tag": "b", "children": [f"{idx}. {away_str} {g['away_score']} : {g['home_score']} {home_str}"]},
                            f"\n{res_str}",
                        ],
                    }
                )

        if len(all_games) > len(day_games):
            nodes.append({"tag": "hr", "children": []})
            nodes.append({"tag": "h3", "children": [f"📜 歷史完賽明細（累計 {len(all_games)} 場）"]})
            for g in all_games:
                if g["tw_date"] == tw_date_str:
                    continue
                nodes.append(
                    {
                        "tag": "p",
                        "children": [
                            f"[{g['tw_date']}] {g['away_team_zh']}({g['away_owner_name']}) {g['away_score']} : {g['home_score']} "
                            f"{g['home_team_zh']}({g['home_owner_name']}) ➔ {g['winner_owner_name']} +${g['amount_ntd']}"
                        ],
                    }
                )

        page_resp = requests.post(
            "https://api.telegra.ph/createPage",
            json={
                "access_token": access_token,
                "title": f"🏀 NBA 2026-27 分隊戰報與獎金榜 ({tw_date_str})",
                "author_name": "NBA 2026-27 分隊戰報中心",
                "content": json.dumps(nodes, ensure_ascii=False),
                "return_content": False,
            },
            timeout=15,
        ).json()

        if page_resp.get("ok"):
            return page_resp["result"]["url"]
    except Exception as e:
        print(f"⚠️ Telegraph 線上報表發布失敗: {e}")

    return None


def format_daily_report(
    conn: sqlite3.Connection, tw_date_str: str, config: dict
) -> Tuple[str, int]:
    """
    產生指定台灣日期的每日戰報與累計排行榜訊息文字。
    回傳 (訊息內容, 當日比賽場數)。
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM games WHERE tw_date = ? ORDER BY game_id",
        (tw_date_str,),
    )
    day_games = [dict(r) for r in cur.fetchall()]
    us_date_str = tw_date_to_us_date(tw_date_str)
    bet_per_point = int(config.get("bet_per_point", 5))

    lines = []
    lines.append(f"🏀 【NBA 2026-27 分隊戰報】")
    lines.append(f"📅 台灣日期：{tw_date_str}（美國賽程 {us_date_str}）")
    lines.append(f"💵 計價規則：每 1 分差 = {bet_per_point} 元台幣")
    lines.append("━━━━━━━━━━━━━━━━━━━━")

    if not day_games:
        lines.append("😴 本日無已完賽的 NBA 例行賽。")
    else:
        lines.append(f"🔥 【本日對戰結果】（共 {len(day_games)} 場）")
        daily_stats = {
            code: {"name": name, "w": 0, "l": 0, "money": 0}
            for code, name in config["players"].items()
        }

        for idx, g in enumerate(day_games, 1):
            away_str = f"{g['away_team_zh']}({g['away_owner_name']})"
            home_str = f"{g['home_team_zh']}({g['home_owner_name']})"
            score_str = f"{g['away_score']} : {g['home_score']}"
            diff = g["point_diff"]
            amt = g["amount_ntd"]

            w_code = g["winner_owner_code"]
            l_code = g["loser_owner_code"]
            daily_stats[w_code]["w"] += 1
            daily_stats[l_code]["l"] += 1
            daily_stats[w_code]["money"] += amt
            daily_stats[l_code]["money"] -= amt

            lines.append(f"{idx}. {away_str} {score_str} {home_str}")
            if g["is_civil_war"]:
                lines.append(
                    f"   🤝 內戰（{g['winner_owner_name']}）：{g['winner_team_zh']} 贏 {diff} 分 ➔ 1勝1敗 / 0 元"
                )
            else:
                lines.append(
                    f"   🏆 {g['winner_owner_name']}({g['winner_team_zh']}) 贏 {diff} 分 ➔ "
                    f"{g['winner_owner_name']} +{amt}元 ｜ {g['loser_owner_name']} -{amt}元"
                )

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append("💰 【本日個人單日結算】")
        sorted_daily = sorted(
            daily_stats.values(),
            key=lambda x: (x["money"], x["w"], -x["l"]),
            reverse=True,
        )
        for p in sorted_daily:
            if p["w"] == 0 and p["l"] == 0:
                lines.append(f"• {p['name']:<6}：今日無出賽 (0 元)")
            else:
                sign = "+" if p["money"] >= 0 else ""
                lines.append(
                    f"• {p['name']:<6}：{p['w']}勝 {p['l']}敗 ｜ 單日 {sign}{p['money']} 元"
                )

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("📊 【賽季累計戰績 & 損益排行榜】")
    standings = get_standings(conn, up_to_tw_date=tw_date_str)
    for rank, p in enumerate(standings, 1):
        sign = "+" if p["net_money"] >= 0 else ""
        diff_sign = "+" if p["net_points"] >= 0 else ""
        lines.append(
            f"{rank}. {p['name']:<6} ({p['code']})：{p['wins']}勝 {p['losses']}敗 "
            f"({p['win_pct']:.1f}%) ｜ 淨分差 {diff_sign}{p['net_points']} ｜ 累計 {sign}{p['net_money']} 元"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("📋 【各玩家旗下球隊戰績】")
    team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str)
    teams_by_owner: Dict[str, List[dict]] = {}
    for t in team_rows:
        teams_by_owner.setdefault(t["owner_code"], []).append(t)

    for p in standings:
        code = p["code"]
        t_list = teams_by_owner.get(code, [])
        t_parts = [f"{t['name_zh']}({t['wins']}-{t['losses']})" for t in t_list]
        lines.append(f"• {p['name']}：{'、'.join(t_parts)}")

    # ── NBA Cup 季中錦標賽 5人特別賽 ──
    cup_data = get_nba_cup_data(conn, config, up_to_tw_date=tw_date_str)
    cup_standings = cup_data["standings"]
    cup_com = cup_data["com"]
    cup_share = cup_data["com_share_each"]
    cup_today_games = [cg for cg in cup_data["games"] if cg["tw_date"] == tw_date_str]

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🏆 【NBA Cup 季中錦標賽 ‧ 5人特別賽】")
    if cup_today_games:
        lines.append(f"🔥 本日 NBA Cup 對戰（共 {len(cup_today_games)} 場）：")
        for idx, cg in enumerate(cup_today_games, 1):
            lines.append(
                f"{idx}. {cg['away_team_zh']}({cg['away_owners_str']}) {cg['away_score']} : "
                f"{cg['home_score']} {cg['home_team_zh']}({cg['home_owners_str']})"
            )
            lines.append(f"   ➔ {cg['summary_text']}")
    else:
        lines.append("• 本日無已完賽的 NBA Cup 玩家相關對戰")

    com_sign = "+" if cup_com["total_money"] >= 0 else ""
    share_sign = "+" if cup_share >= 0 else ""
    champ_bet = cup_data.get("champion_bet", {})
    lines.append(
        f"🤖 COM 累計：{cup_com['wins']}勝 {cup_com['losses']}敗 ｜ 帳面 {com_sign}{cup_com['total_money']} 元 "
        f"（5人平分每人 {share_sign}{cup_share} 元）"
    )
    if champ_bet.get("is_settled") and champ_bet.get("champion_team"):
        lines.append(
            f"👑 冠軍彩金（總彩池 NT$ {champ_bet['total_pool']}）：冠軍 {champ_bet['champion_team_zh']} ｜ "
            f"猜中者 {'、'.join(champ_bet['winner_names'])}（每人分得 NT$ {champ_bet['payout_each']}，淨賺 +{champ_bet['payout_each'] - champ_bet['entry_fee']}）"
        )
    else:
        lines.append(
            f"👑 冠軍彩金（待開獎）：5人各出 NT$ {champ_bet.get('entry_fee', 100)}，總彩池 NT$ {champ_bet.get('total_pool', 500)}，猜中冠軍隊者平分"
        )
    lines.append("📊 【NBA Cup 累計損益排行榜（含平分 COM + 冠軍彩金）】")
    for rank, cp in enumerate(cup_standings, 1):
        d_sign = "+" if cp["direct_money"] >= 0 else ""
        s_sign = "+" if cp["com_share"] >= 0 else ""
        ch_m = cp.get("champion_money", 0)
        ch_sign = "+" if ch_m >= 0 else ""
        f_sign = "+" if cp["final_money"] >= 0 else ""
        t_parts = [f"{r['name_zh']}({r['wins']}-{r['losses']})" for r in cp["team_records"].values()]
        champ_part = f" ｜ 冠軍彩金 {ch_sign}{ch_m}" if champ_bet.get("is_settled") else ""
        lines.append(
            f"{rank}. {cp['name']:<6} [{'/'.join(t_parts)}]：{cp['wins']}勝 {cp['losses']}敗 ｜ "
            f"個人 {d_sign}{cp['direct_money']} ｜ 平分COM {s_sign}{cp['com_share']}{champ_part} ｜ "
            f"實拿 {f_sign}{cp['final_money']} 元"
        )

    return "\n".join(lines), len(day_games)


def send_telegram_message(
    text: str,
    config: dict,
    telegraph_url: Optional[str] = None,
    dashboard_url: Optional[str] = None,
) -> bool:
    """
    透過 Telegram Bot API 發送訊息（支援多個 Chat ID 以及底部網頁按鈕）。
    支援環境變數 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 或 config.json。
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or config.get("telegram_bot_token", "")
    raw_chat_id = os.environ.get("TELEGRAM_CHAT_ID") or config.get("telegram_chat_id", "")

    if not token or token == "YOUR_BOT_TOKEN_HERE" or not raw_chat_id or raw_chat_id == "YOUR_CHAT_ID_HERE":
        print("\n⚠️ [提示] 尚未設定 Telegram Bot Token 或 Chat ID（請在 config.json 填入）。")
        print("   本次僅將戰報寫入 SQLite 資料庫並顯示於畫面，略過發送 Telegram。")
        return False

    chat_ids = [c.strip() for c in str(raw_chat_id).split(",") if c.strip() and "YOUR_" not in c]

    buttons = []
    extra_lines = []
    if dashboard_url:
        extra_lines.append(f"🌐 互動式美化儀表板：{dashboard_url}")
        buttons.append([{"text": "📊 開啟互動式美化儀表板", "url": dashboard_url}])
    if telegraph_url:
        extra_lines.append(f"📱 線上即時戰報網頁：{telegraph_url}")
        buttons.append([{"text": "📱 點此查看線上完整戰報 (免開機)", "url": telegraph_url}])

    full_text = text
    if extra_lines:
        full_text += "\n━━━━━━━━━━━━━━━━━━━━\n" + "\n".join(extra_lines)

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    any_ok = False
    for cid in chat_ids:
        payload: dict = {
            "chat_id": cid,
            "text": full_text,
            "disable_web_page_preview": False,
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}

        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"❌ Telegram 發送至 {cid} 失敗 (HTTP {resp.status_code}): {resp.text}")
            continue

        res_json = resp.json()
        if not res_json.get("ok"):
            print(f"❌ Telegram API 回傳錯誤 ({cid}): {res_json}")
            continue

        any_ok = True

    if any_ok:
        print("✅ Telegram 戰報訊息（含線上網頁按鈕）已成功發送！")
    return any_ok


def mark_date_notified(conn: sqlite3.Connection, tw_date_str: str) -> None:
    cur = conn.cursor()
    cur.execute("UPDATE games SET telegram_notified = 1 WHERE tw_date = ?", (tw_date_str,))
    conn.commit()


def publish_to_github_pages(html_path: str, config: dict) -> Optional[str]:
    """
    將最新的 report.html 透過 GitHub REST API 自動上傳同步至 GitHub Pages (index.html & report.html)。
    免裝 Git，任何知道網址的人打開瀏覽器就能直接看到完整美化報表！
    """
    gh_token = os.environ.get("GITHUB_TOKEN") or config.get("github_token", "")
    gh_owner = config.get("github_owner", "")
    gh_repo = config.get("github_repo", "NBA2026")

    if not gh_token or "YOUR_" in gh_token or not gh_owner:
        return config.get("public_web_url", "").strip() or None

    headers = {
        "Authorization": f"token {gh_token}",
        "Accept": "application/vnd.github+json",
    }

    try:
        with open(html_path, "rb") as f:
            b64_content = base64.b64encode(f.read()).decode("utf-8")

        for target_file in ("index.html", "report.html"):
            api_url = f"https://api.github.com/repos/{gh_owner}/{gh_repo}/contents/{target_file}"
            get_resp = requests.get(api_url, headers=headers, timeout=15)
            payload = {
                "message": f"Auto update NBA 2026-27 report ({datetime.datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')})",
                "content": b64_content,
            }
            if get_resp.status_code == 200:
                payload["sha"] = get_resp.json().get("sha")

            put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
            if put_resp.status_code not in (200, 201):
                print(f"⚠️ GitHub Pages 更新 {target_file} 失敗 ({put_resp.status_code}): {put_resp.text}")
                return config.get("public_web_url", "").strip() or None

        pages_url = f"https://{gh_owner}.github.io/{gh_repo}/"
        return pages_url
    except Exception as e:
        print(f"⚠️ GitHub Pages 自動上傳發生例外: {e}")
        return config.get("public_web_url", "").strip() or None


def run_for_date(
    tw_date_str: str,
    config: dict,
    force_resend: bool = False,
    no_telegram: bool = False,
    open_browser: bool = False,
    no_telegraph: bool = False,
    no_github: bool = False,
) -> None:
    conn = get_db_connection(config["db_path"])
    try:
        init_db(conn, config)
        print(f"🔄 正在同步從開季日 ({config.get('season_start_tw_date')}) 至 {tw_date_str} 的例行賽資料...")
        sync_season_to_date(conn, tw_date_str, config)

        report_text, game_count = format_daily_report(conn, tw_date_str, config)
        print("\n" + report_text + "\n")

        html_path = generate_html_report(conn, tw_date_str, config)
        print(f"🌐 已產生本地美化 HTML 報表：{html_path}")

        if no_github:
            dashboard_url = config.get("public_web_url", "").strip() or None
            print("⏭️ 已略過程式內建 GitHub 上傳（改由外部排程上傳）。")
        else:
            dashboard_url = publish_to_github_pages(html_path, config)
            if dashboard_url:
                print(f"🚀 已自動同步上傳至 GitHub Pages 公開網址：{dashboard_url}")

        telegraph_url = None if no_telegraph else publish_to_telegraph(conn, tw_date_str, config)
        if telegraph_url:
            print(f"☁️ 已自動發布線上公開戰報網頁 (Telegraph)：{telegraph_url}")

        if open_browser:
            try:
                import webbrowser
                webbrowser.open(f"file:///{html_path.replace(os.sep, '/')}")
            except Exception as e:
                print(f"⚠️ 無法自動開啟瀏覽器: {e}")

        if no_telegram:
            return

        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM games WHERE tw_date = ? AND telegram_notified = 0",
            (tw_date_str,),
        )
        unnotified_cnt = cur.fetchone()["cnt"]

        if game_count > 0 and (unnotified_cnt > 0 or force_resend):
            sent = send_telegram_message(
                report_text,
                config,
                telegraph_url=telegraph_url,
                dashboard_url=dashboard_url,
            )
            if sent:
                mark_date_notified(conn, tw_date_str)
        elif game_count == 0 and force_resend:
            send_telegram_message(
                report_text,
                config,
                telegraph_url=telegraph_url,
                dashboard_url=dashboard_url,
            )
        elif game_count > 0 and unnotified_cnt == 0:
            print(f"ℹ️ {tw_date_str} 的比賽先前已發送過 Telegram 通知（若要重發請加上 --resend）。")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="NBA 2026-27 分隊每日比分紀錄與 Telegram 推播程式")
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="指定台灣日期 (格式 YYYY-MM-DD)，預設為今天",
    )
    parser.add_argument(
        "--resend",
        action="store_true",
        help="強制重新發送當日 Telegram 通知",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="只更新資料庫並印出報表，不發送 Telegram",
    )
    parser.add_argument(
        "--no-telegraph",
        action="store_true",
        help="不發布 Telegraph 線上戰報",
    )
    parser.add_argument(
        "--no-github",
        action="store_true",
        help="不使用程式內建 GitHub 上傳（改由外部排程上傳 report.html）",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="執行完畢後自動用瀏覽器打開 report.html 報表",
    )
    parser.add_argument(
        "--schedule",
        type=str,
        default=None,
        help="每日定時執行時間 (24小時制 HH:MM，例如 15:00)，設定後程式會常駐每日執行",
    )
    args = parser.parse_args()

    config = load_config()
    target_date = args.date or datetime.datetime.now(TW_TZ).date().strftime("%Y-%m-%d")

    if args.schedule:
        print(f"⏰ 已啟動每日排程模式，將在每天台灣時間 {args.schedule} 自動抓取比分並推播 Telegram...")
        run_for_date(
            target_date,
            config,
            force_resend=args.resend,
            no_telegram=args.no_telegram,
            open_browser=args.open,
            no_telegraph=args.no_telegraph,
            no_github=args.no_github,
        )
        last_run_date = None
        while True:
            now = datetime.datetime.now(TW_TZ)
            hhmm = now.strftime("%H:%M")
            today_str = now.strftime("%Y-%m-%d")
            if hhmm == args.schedule and last_run_date != today_str:
                print(f"\n[{now.strftime('%Y-%m-%d %H:%M:%S')}] 觸發每日定時任務...")
                try:
                    run_for_date(today_str, config, force_resend=False, no_telegram=args.no_telegram, no_telegraph=args.no_telegraph, no_github=args.no_github)
                    last_run_date = today_str
                except Exception as e:
                    print(f"❌ 執行發生錯誤: {e}")
            time.sleep(20)
    else:
        run_for_date(
            target_date,
            config,
            force_resend=args.resend,
            no_telegram=args.no_telegram,
            open_browser=args.open,
            no_telegraph=args.no_telegraph,
            no_github=args.no_github,
        )


if __name__ == "__main__":
    main()
