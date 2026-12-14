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
            draft_round INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (owner_code) REFERENCES players(code)
        )
        """
    )
    try:
        cur.execute("ALTER TABLE teams ADD COLUMN draft_round INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError:
        pass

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
            telegram_notified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )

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
            sidebet_points INTEGER NOT NULL DEFAULT 0,
            sidebet_money_ntd INTEGER NOT NULL DEFAULT 0,
            total_points INTEGER NOT NULL DEFAULT 0,
            total_money_ntd INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    for col_def in (
        "sidebet_points INTEGER NOT NULL DEFAULT 0",
        "sidebet_money_ntd INTEGER NOT NULL DEFAULT 0",
        "total_points INTEGER NOT NULL DEFAULT 0",
        "total_money_ntd INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            cur.execute(f"ALTER TABLE player_standings ADD COLUMN {col_def}")
        except sqlite3.OperationalError:
            pass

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
            net_points INTEGER NOT NULL DEFAULT 0,
            net_money_ntd INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    try:
        cur.execute("ALTER TABLE team_standings ADD COLUMN net_points INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS side_bets (
            id INTEGER PRIMARY KEY,
            team1_en TEXT NOT NULL,
            team1_zh TEXT NOT NULL,
            team1_pts INTEGER NOT NULL DEFAULT 0,
            team2_en TEXT NOT NULL,
            team2_zh TEXT NOT NULL,
            team2_pts INTEGER NOT NULL DEFAULT 0,
            diff_pts INTEGER NOT NULL DEFAULT 0,
            amount_ntd INTEGER NOT NULL DEFAULT 0,
            player1_name TEXT NOT NULL,
            player2_name TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )

    # 寫入或更新玩家資料 (先移除已不在設定檔中的舊玩家)
    cur.execute("DELETE FROM players")
    for code, name in config["players"].items():
        cur.execute(
            "INSERT OR REPLACE INTO players (code, name) VALUES (?, ?)",
            (code, name),
        )

    # 寫入或更新 30 支球隊資料
    for t in config["teams"]:
        cur.execute(
            """
            INSERT OR REPLACE INTO teams (id, conference, name_zh, name_en, abbr, owner_code, draft_round)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (t["id"], t["conference"], t["name_zh"], t["name_en"], t["abbr"], t["owner"], t.get("round", 1)),
        )

    # 若資料庫已有歷史比賽紀錄，同步更新所有比賽的所屬玩家、內戰狀態與金額，確保更換分隊名單後立即生效
    team_by_en = {t["name_en"]: t for t in config["teams"]}
    players_map = config["players"]
    bet_per_point = int(config.get("bet_per_point", 5))
    cur.execute("SELECT game_id, away_team_en, home_team_en, away_score, home_score, point_diff FROM games")
    existing_games = cur.fetchall()
    for g in existing_games:
        aw_team = team_by_en.get(g["away_team_en"])
        hm_team = team_by_en.get(g["home_team_en"])
        if not aw_team or not hm_team:
            continue
        aw_code = aw_team["owner"]
        hm_code = hm_team["owner"]
        aw_name = players_map[aw_code]
        hm_name = players_map[hm_code]
        if int(g["home_score"]) > int(g["away_score"]):
            w_code, w_name = hm_code, hm_name
            l_code, l_name = aw_code, aw_name
        else:
            w_code, w_name = aw_code, aw_name
            l_code, l_name = hm_code, hm_name
        diff = int(g["point_diff"])
        is_cw = 1 if (w_code == l_code) else 0
        amt = 0 if is_cw else diff * bet_per_point
        cur.execute(
            """
            UPDATE games SET
                away_owner_code = ?, away_owner_name = ?,
                home_owner_code = ?, home_owner_name = ?,
                winner_owner_code = ?, winner_owner_name = ?,
                loser_owner_code = ?, loser_owner_name = ?,
                amount_ntd = ?, is_civil_war = ?
            WHERE game_id = ?
            """,
            (
                aw_code, aw_name,
                hm_code, hm_name,
                w_code, w_name,
                l_code, l_name,
                amt, is_cw,
                g["game_id"],
            ),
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
                    point_diff, amount_ntd, is_civil_war, telegram_notified, created_at
                ) VALUES (
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, 0, ?
                )
                """,
                (
                    g["game_id"], g["us_date"], g["tw_date"],
                    g["away_team_en"], g["away_team_zh"], g["away_owner_code"], g["away_owner_name"], g["away_score"],
                    g["home_team_en"], g["home_team_zh"], g["home_owner_code"], g["home_owner_name"], g["home_score"],
                    g["winner_team_en"], g["winner_team_zh"], g["winner_owner_code"], g["winner_owner_name"],
                    g["loser_team_en"], g["loser_team_zh"], g["loser_owner_code"], g["loser_owner_name"],
                    g["point_diff"], g["amount_ntd"], g["is_civil_war"], now_str,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE games SET
                    away_score = ?, home_score = ?,
                    winner_team_en = ?, winner_team_zh = ?, winner_owner_code = ?, winner_owner_name = ?,
                    loser_team_en = ?, loser_team_zh = ?, loser_owner_code = ?, loser_owner_name = ?,
                    point_diff = ?, amount_ntd = ?, is_civil_war = ?
                WHERE game_id = ?
                """,
                (
                    g["away_score"], g["home_score"],
                    g["winner_team_en"], g["winner_team_zh"], g["winner_owner_code"], g["winner_owner_name"],
                    g["loser_team_en"], g["loser_team_zh"], g["loser_owner_code"], g["loser_owner_name"],
                    g["point_diff"], g["amount_ntd"], g["is_civil_war"],
                    g["game_id"],
                ),
            )

    conn.commit()
    return new_count


def refresh_standings_tables(conn: sqlite3.Connection, config: Optional[dict] = None) -> None:
    """
    將目前最新累計的玩家戰績、球隊戰績與外插表同步寫入資料庫的 player_standings、team_standings、side_bets 資料表，
    方便直接打開 SQLite 檢視。
    """
    if config is None:
        config = load_config()
    now_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.cursor()

    p_rows = get_standings(conn, config=config)
    cur.execute("DELETE FROM player_standings")
    for rank, p in enumerate(p_rows, 1):
        cur.execute(
            """
            INSERT INTO player_standings (
                rank, code, name, wins, losses, civil_wars, win_pct,
                net_points, net_money_ntd,
                sidebet_points, sidebet_money_ntd,
                total_points, total_money_ntd,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                p["sb_points"],
                p["sb_money"],
                p["total_points"],
                p["total_money"],
                now_str,
            ),
        )

    t_rows = get_team_standings(conn, config=config)
    cur.execute("DELETE FROM team_standings")
    for t in t_rows:
        cur.execute(
            """
            INSERT INTO team_standings (
                team_id, conference, name_zh, name_en, abbr, owner_code, owner_name,
                wins, losses, net_points, net_money_ntd, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                t["net_points"],
                t["net_money"],
                now_str,
            ),
        )

    sb_data = get_side_bets_results(conn, config=config)
    cur.execute("DELETE FROM side_bets")
    for sb in sb_data["rows"]:
        cur.execute(
            """
            INSERT INTO side_bets (
                id, team1_en, team1_zh, team1_pts,
                team2_en, team2_zh, team2_pts,
                diff_pts, amount_ntd, player1_name, player2_name, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sb["id"],
                sb["team1_en"],
                sb["team1_zh"],
                sb["team1_pts"],
                sb["team2_en"],
                sb["team2_zh"],
                sb["team2_pts"],
                sb["diff_pts"],
                sb["amount_ntd"],
                sb["player1_name"],
                sb["player2_name"],
                sb["note"],
                now_str,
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


def get_team_standings(
    conn: sqlite3.Connection,
    up_to_tw_date: Optional[str] = None,
    config: Optional[dict] = None,
) -> List[dict]:
    """
    計算各支球隊的戰績、勝負分 (net_points) 與為主人貢獻的損益 (net_money)。
    """
    if config is None:
        config = load_config()
    bet_per_point = int(config.get("bet_per_point", 10))

    cur = conn.cursor()
    cur.execute(
        """
        SELECT t.id, t.conference, t.name_zh, t.name_en, t.abbr, t.owner_code, t.draft_round, p.name AS owner_name
        FROM teams t
        JOIN players p ON t.owner_code = p.code
        ORDER BY t.draft_round, t.id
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
            "net_points": 0,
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
        diff = int(g["point_diff"])
        amt = int(g["amount_ntd"])
        is_cw = int(g["is_civil_war"])
        teams[w_en]["wins"] += 1
        teams[l_en]["losses"] += 1
        # 球隊真實 NBA 淨勝分（外插比對依據）：全部比賽皆計入（含同玩家內戰）
        teams[w_en]["net_points"] += diff
        teams[l_en]["net_points"] -= diff
        # 為主人貢獻的季賽獎金：同玩家內戰金額互相抵消為 0 元
        if not is_cw:
            teams[w_en]["net_money"] += amt
            teams[l_en]["net_money"] -= amt

    return list(teams.values())


def get_side_bets_results(
    conn: sqlite3.Connection,
    up_to_tw_date: Optional[str] = None,
    config: Optional[dict] = None,
) -> dict:
    """
    計算外插表 (side_bets) 全部 124 筆對戰的最新勝負分與金額，並匯總各玩家的外插總分與外插總損益。
    規則：
      - 每筆外插：左方球隊 (team1) 對應 左方下注者 (player1)；右方球隊 (team2) 對應 右方下注者 (player2)
      - 分差 diff_pts = team1 目前勝負分 (net_points) - team2 目前勝負分 (net_points)
      - 勝負金額 amount_ntd = diff_pts * bet_per_point
      - 若 diff_pts > 0：player1 贏得 +amount_ntd 元，player2 輸掉 -amount_ntd 元
      - 若 diff_pts < 0：player1 輸掉 amount_ntd 元 (表上顯示紅字括號)，player2 贏得 +abs(amount_ntd) 元
    """
    if config is None:
        config = load_config()
    bet_per_point = int(config.get("bet_per_point", 10))

    team_rows = get_team_standings(conn, up_to_tw_date=up_to_tw_date, config=config)
    team_map = {t["name_en"]: t for t in team_rows}

    players_map = config.get("players", {})
    name_to_code = {name: code for code, name in players_map.items()}

    player_summary = {
        code: {
            "code": code,
            "name": name,
            "sb_wins": 0,
            "sb_losses": 0,
            "sb_ties": 0,
            "sb_count": 0,
            "sb_points": 0,
            "sb_money": 0,
        }
        for code, name in players_map.items()
    }

    codes = list(players_map.keys())
    h2h_sb_money: Dict[str, Dict[str, int]] = {c1: {c2: 0 for c2 in codes} for c1 in codes}
    h2h_sb_wl: Dict[str, Dict[str, Tuple[int, int]]] = {c1: {c2: (0, 0) for c2 in codes} for c1 in codes}

    side_bets_cfg = config.get("side_bets", [])
    rows = []

    for item in side_bets_cfg:
        rid = int(item["id"])
        t1_en = item["team1"]
        t2_en = item["team2"]
        p1_name = item["player1"]
        p2_name = item["player2"]
        note = item.get("note", "")

        t1 = team_map.get(t1_en, {"name_zh": t1_en, "net_points": 0, "net_money": 0})
        t2 = team_map.get(t2_en, {"name_zh": t2_en, "net_points": 0, "net_money": 0})

        t1_pts = int(t1["net_points"])
        t2_pts = int(t2["net_points"])
        diff_pts = t1_pts - t2_pts
        amt = diff_pts * bet_per_point

        p1_code = name_to_code.get(p1_name, p1_name[:1])
        p2_code = name_to_code.get(p2_name, p2_name[:1])

        if p1_code in player_summary:
            player_summary[p1_code]["sb_count"] += 1
            player_summary[p1_code]["sb_points"] += diff_pts
            player_summary[p1_code]["sb_money"] += amt
            if diff_pts > 0:
                player_summary[p1_code]["sb_wins"] += 1
            elif diff_pts < 0:
                player_summary[p1_code]["sb_losses"] += 1
            else:
                player_summary[p1_code]["sb_ties"] += 1

        if p2_code in player_summary:
            player_summary[p2_code]["sb_count"] += 1
            player_summary[p2_code]["sb_points"] -= diff_pts
            player_summary[p2_code]["sb_money"] -= amt
            if diff_pts < 0:
                player_summary[p2_code]["sb_wins"] += 1
            elif diff_pts > 0:
                player_summary[p2_code]["sb_losses"] += 1
            else:
                player_summary[p2_code]["sb_ties"] += 1

        if p1_code in h2h_sb_money and p2_code in h2h_sb_money and p1_code != p2_code:
            h2h_sb_money[p1_code][p2_code] += amt
            h2h_sb_money[p2_code][p1_code] -= amt
            if diff_pts > 0:
                w1, l1 = h2h_sb_wl[p1_code][p2_code]
                h2h_sb_wl[p1_code][p2_code] = (w1 + 1, l1)
                w2, l2 = h2h_sb_wl[p2_code][p1_code]
                h2h_sb_wl[p2_code][p1_code] = (w2, l2 + 1)
            elif diff_pts < 0:
                w1, l1 = h2h_sb_wl[p1_code][p2_code]
                h2h_sb_wl[p1_code][p2_code] = (w1, l1 + 1)
                w2, l2 = h2h_sb_wl[p2_code][p1_code]
                h2h_sb_wl[p2_code][p1_code] = (w2 + 1, l2)

        if diff_pts > 0:
            winner_name = p1_name
            loser_name = p2_name
        elif diff_pts < 0:
            winner_name = p2_name
            loser_name = p1_name
        else:
            winner_name = "平手"
            loser_name = "平手"

        rows.append(
            {
                "id": rid,
                "team1_en": t1_en,
                "team1_zh": t1["name_zh"],
                "team1_pts": t1_pts,
                "team2_en": t2_en,
                "team2_zh": t2["name_zh"],
                "team2_pts": t2_pts,
                "diff_pts": diff_pts,
                "amount_ntd": amt,
                "player1_code": p1_code,
                "player1_name": p1_name,
                "player2_code": p2_code,
                "player2_name": p2_name,
                "winner_name": winner_name,
                "loser_name": loser_name,
                "note": note,
            }
        )

    return {
        "rows": rows,
        "player_summary": player_summary,
        "h2h_sb_money": h2h_sb_money,
        "h2h_sb_wl": h2h_sb_wl,
    }


def get_standings(
    conn: sqlite3.Connection,
    up_to_tw_date: Optional[str] = None,
    config: Optional[dict] = None,
) -> List[dict]:
    """
    計算 5 位玩家的累計戰績，同時包含：
      - 季賽戰績 (wins, losses, civil_wars, win_pct, net_points, net_money)
      - 外插戰績 (sb_wins, sb_losses, sb_ties, sb_count, sb_points, sb_money)
      - 合併總計 (total_points = net_points + sb_points, total_money = net_money + sb_money)
    """
    if config is None:
        config = load_config()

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
            "sb_wins": 0,
            "sb_losses": 0,
            "sb_ties": 0,
            "sb_count": 0,
            "sb_points": 0,
            "sb_money": 0,
            "total_points": 0,
            "total_money": 0,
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

    sb_data = get_side_bets_results(conn, up_to_tw_date=up_to_tw_date, config=config)
    sb_summary = sb_data["player_summary"]

    result = list(players.values())
    for p in result:
        code = p["code"]
        total = p["wins"] + p["losses"]
        p["win_pct"] = (p["wins"] / total * 100.0) if total > 0 else 0.0
        if code in sb_summary:
            s = sb_summary[code]
            p["sb_wins"] = s["sb_wins"]
            p["sb_losses"] = s["sb_losses"]
            p["sb_ties"] = s["sb_ties"]
            p["sb_count"] = s["sb_count"]
            p["sb_points"] = s["sb_points"]
            p["sb_money"] = s["sb_money"]
        p["total_points"] = p["net_points"] + p["sb_points"]
        p["total_money"] = p["net_money"] + p["sb_money"]

    # 依合併總損益金額 (total_money) 由高到低排序，同金額則依季賽損益與勝場排序
    result.sort(key=lambda x: (x["total_money"], x["net_money"], x["wins"], -x["losses"]), reverse=True)
    return result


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

    standings = get_standings(conn, up_to_tw_date=tw_date_str, config=config)
    team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str, config=config)
    sb_data = get_side_bets_results(conn, up_to_tw_date=tw_date_str, config=config)
    sb_rows = sb_data["rows"]
    h2h_sb_money = sb_data["h2h_sb_money"]
    h2h_sb_wl = sb_data["h2h_sb_wl"]

    teams_by_owner: Dict[str, List[dict]] = {}
    team_abbr_by_en: Dict[str, str] = {}
    for t in team_rows:
        teams_by_owner.setdefault(t["owner_code"], []).append(t)
        team_abbr_by_en[t["name_en"]] = t["abbr"].lower()

    def logo_url(team_en: str) -> str:
        abbr = team_abbr_by_en.get(team_en, "nba")
        return f"https://a.espncdn.com/i/teamlogos/nba/500/{abbr}.png"

    owner_colors = {
        "Z": "#2563eb",  # 皇家藍 (志旭)
        "F": "#10b981",  # 翡翠綠 (Fat)
        "S": "#8b5cf6",  # 亮紫 (Saiman)
        "M": "#f59e0b",  # 琥珀橘 (茂哥)
        "6": "#ec4899",  # 玫瑰粉 (Sixers)
        "D": "#2563eb",
        "E": "#8b5cf6",
        "L": "#10b981",
        "C": "#f59e0b",
    }

    # 計算每日累計損益走勢 (供折線圖使用)
    all_dates_asc = sorted({g["tw_date"] for g in all_games})
    if not all_dates_asc:
        all_dates_asc = [tw_date_str]

    players_codes = [p["code"] for p in standings]
    player_names = {p["code"]: p["name"] for p in standings}

    daily_cum_money: Dict[str, List[int]] = {c: [] for c in players_codes}
    daily_cum_total_money: Dict[str, List[int]] = {c: [] for c in players_codes}
    running_money: Dict[str, int] = {c: 0 for c in players_codes}

    for d in all_dates_asc:
        day_g = [g for g in all_games if g["tw_date"] == d]
        for g in day_g:
            if not g["is_civil_war"]:
                w = g["winner_owner_code"]
                l = g["loser_owner_code"]
                amt = int(g["amount_ntd"])
                running_money[w] += amt
                running_money[l] -= amt
        day_sb = get_side_bets_results(conn, up_to_tw_date=d, config=config)["player_summary"]
        for c in players_codes:
            reg_m = running_money[c]
            sb_m = day_sb.get(c, {}).get("sb_money", 0)
            daily_cum_money[c].append(reg_m)
            daily_cum_total_money[c].append(reg_m + sb_m)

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
    top_total_player = standings[0] if standings else {
        "name": "-", "total_money": 0, "total_points": 0, "net_money": 0, "net_points": 0,
        "sb_money": 0, "sb_points": 0, "wins": 0, "losses": 0,
    }
    top_reg_player = max(standings, key=lambda x: (x["net_money"], x["wins"])) if standings else top_total_player
    top_sb_player = max(standings, key=lambda x: (x["sb_money"], x["sb_wins"])) if standings else top_total_player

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
        psign = "+" if t["net_points"] >= 0 else ""
        cls = "growth-pos" if t["net_money"] >= 0 else "growth-neg"
        arrow = "↑" if t["net_money"] >= 0 else "↓"
        top_teams_rows_html.append(
            f"""
            <tr>
                <td>
                    <div class="tp-team">
                        <img src="{logo_url(t['name_en'])}" alt="{t['name_zh']}" onerror="this.style.display='none'">
                        <div>
                            <div class="tp-name">{t['name_zh']} <small style="color:#64748b">({psign}{t['net_points']}分)</small></div>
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
        tsign = "+" if p["total_money"] >= 0 else ""
        donut_legend_html.append(
            f"""
            <div class="legend-item">
                <div class="legend-left">
                    <span class="legend-dot" style="background:{c}"></span>
                    <span class="legend-name">{p['name']} ({p['wins']}勝)</span>
                </div>
                <div class="legend-right">
                    <b>{share_pct}%</b>
                    <small class="{'pos-txt' if p['total_money']>=0 else 'neg-txt'}">(總計 {tsign}${p['total_money']:,})</small>
                </div>
            </div>
            """
        )

    # 5 人完整排行榜 HTML (明確分開：季賽總分/金額、外插總分/金額、合併總分/金額)
    standings_table_html = []
    for idx, p in enumerate(standings, 1):
        badge = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"#{idx}"
        c = owner_colors.get(p["code"], "#2563eb")

        reg_msign = "+" if p["net_money"] > 0 else ""
        reg_psign = "+" if p["net_points"] > 0 else ""
        reg_cls = "pos-txt" if p["net_money"] > 0 else ("neg-txt" if p["net_money"] < 0 else "muted-txt")

        sb_msign = "+" if p["sb_money"] > 0 else ""
        sb_psign = "+" if p["sb_points"] > 0 else ""
        sb_cls = "pos-txt" if p["sb_money"] > 0 else ("neg-txt" if p["sb_money"] < 0 else "muted-txt")

        tot_msign = "+" if p["total_money"] > 0 else ""
        tot_psign = "+" if p["total_points"] > 0 else ""
        tot_cls = "pos-txt" if p["total_money"] > 0 else ("neg-txt" if p["total_money"] < 0 else "muted-txt")

        chips = []
        for t in teams_by_owner.get(p["code"], []):
            tsign = "+" if t["net_money"] > 0 else ""
            tpsign = "+" if t["net_points"] > 0 else ""
            tcls = "pos-txt" if t["net_money"] > 0 else ("neg-txt" if t["net_money"] < 0 else "muted-txt")
            chips.append(
                f'<span class="team-pill">'
                f'<img src="{logo_url(t["name_en"])}" alt="{t["name_zh"]}">'
                f'{t["name_zh"]} <b>{t["wins"]}-{t["losses"]}</b> '
                f'<span class="{tcls}">({tpsign}{t["net_points"]}分/{tsign}${t["net_money"]})</span>'
                f"</span>"
            )

        standings_table_html.append(
            f"""
            <tr data-total="{p['total_money']}" data-reg="{p['net_money']}" data-sb="{p['sb_money']}">
                <td class="rk-col">{badge}</td>
                <td>
                    <div class="p-info">
                        <span class="p-avatar" style="background:{c}">{p['code']}</span>
                        <div>
                            <div class="p-title">{p['name']}</div>
                            <div class="p-sub">內戰 {p['civil_wars']} 場 · 外插 {p['sb_count']} 筆</div>
                        </div>
                    </div>
                </td>
                <td>
                    <div><b>{p['wins']}</b>勝 <b>{p['losses']}</b>敗</div>
                    <div class="mini-pct" style="margin-top:3px">
                        <span style="color:#64748b">{p['win_pct']:.1f}%</span>
                        <div class="mini-bar"><div style="width:{p['win_pct']:.1f}%;background:{c}"></div></div>
                    </div>
                </td>
                <td class="score-cell">
                    <div class="sc-pts {reg_cls}">{reg_psign}{p['net_points']} 分</div>
                    <div class="sc-money {reg_cls}">{reg_msign}NT$ {p['net_money']:,}</div>
                </td>
                <td class="score-cell sb-col">
                    <div class="sc-pts {sb_cls}">{sb_psign}{p['sb_points']} 分</div>
                    <div class="sc-money {sb_cls}">{sb_msign}NT$ {p['sb_money']:,}</div>
                    <div class="sc-sub">{p['sb_wins']}贏 · {p['sb_losses']}輸 · {p['sb_ties']}平</div>
                </td>
                <td class="score-cell total-col">
                    <div class="sc-pts-lg {tot_cls}">{tot_psign}{p['total_points']} 分</div>
                    <div class="sc-money-lg {tot_cls}">{tot_msign}NT$ {p['total_money']:,}</div>
                    <div class="sc-formula">季賽({reg_psign}{p['net_points']}) + 外插({sb_psign}{p['sb_points']})</div>
                </td>
                <td><div class="pills-wrap standings-pills">{"".join(chips)}</div></td>
            </tr>
            """
        )

    # 外插表 (124 筆完整明細 + 30 支球隊目前勝負分速查 + 5 位玩家外插統計卡)
    team_pts_chips_html = []
    for t in sorted(team_rows, key=lambda x: (x["net_points"], x["wins"]), reverse=True):
        tpsign = "+" if t["net_points"] > 0 else ""
        tcls = "pos-txt" if t["net_points"] > 0 else ("neg-txt" if t["net_points"] < 0 else "muted-txt")
        team_pts_chips_html.append(
            f'<span class="team-pill">'
            f'<img src="{logo_url(t["name_en"])}" alt="{t["name_zh"]}">'
            f'<b>{t["name_en"]}</b> ({t["name_zh"]}) '
            f'<b class="{tcls}">{tpsign}{t["net_points"]}分</b>'
            f"</span>"
        )

    sb_player_cards_html = []
    for p in sorted(standings, key=lambda x: (x["sb_money"], x["sb_wins"]), reverse=True):
        c = owner_colors.get(p["code"], "#2563eb")
        s_msign = "+" if p["sb_money"] > 0 else ""
        s_psign = "+" if p["sb_points"] > 0 else ""
        s_cls = "pos-txt" if p["sb_money"] > 0 else ("neg-txt" if p["sb_money"] < 0 else "muted-txt")
        sb_player_cards_html.append(
            f"""
            <div class="sb-pcard" onclick="filterSideBets('{p['name']}', null)" style="cursor:pointer" title="點擊只看 {p['name']} 的外插">
                <div class="sb-pcard-top">
                    <div class="p-info">
                        <span class="p-avatar xs" style="background:{c}">{p['code']}</span>
                        <div class="p-title" style="font-size:0.9rem">{p['name']}</div>
                    </div>
                    <div class="sb-pcard-right">
                        <div class="sc-pts {s_cls}" style="font-size:0.76rem;font-weight:800">外插 {s_psign}{p['sb_points']} 分</div>
                        <div class="sc-money {s_cls}" style="font-size:0.86rem;font-weight:800">{s_msign}NT$ {p['sb_money']:,}</div>
                    </div>
                </div>
                <div class="sb-pcard-sub">
                    <span>共 {p['sb_count']} 筆</span>
                    <span>{p['sb_wins']}贏 / {p['sb_losses']}輸 / {p['sb_ties']}平</span>
                </div>
            </div>
            """
        )

    sb_filter_btns_html = [
        f'<button class="tab-btn sb-tab-btn active" onclick="filterSideBets(\'ALL\', this)">全部外插 ({len(sb_rows)}筆)</button>'
    ]
    for p in standings:
        sb_filter_btns_html.append(
            f'<button class="tab-btn sb-tab-btn" onclick="filterSideBets(\'{p["name"]}\', this)">{p["name"]} 參與 ({p["sb_count"]}筆)</button>'
        )

    sb_table_rows_html = []
    for sb in sb_rows:
        t1_psign = "+" if sb["team1_pts"] > 0 else ""
        t2_psign = "+" if sb["team2_pts"] > 0 else ""
        t1_cls = "pos-txt" if sb["team1_pts"] > 0 else ("neg-txt" if sb["team1_pts"] < 0 else "muted-txt")
        t2_cls = "pos-txt" if sb["team2_pts"] > 0 else ("neg-txt" if sb["team2_pts"] < 0 else "muted-txt")

        amt = sb["amount_ntd"]
        diff_pts = sb["diff_pts"]
        diff_sign = "+" if diff_pts > 0 else ""
        # 仿照 Excel 外插表：正數顯示 220，負數顯示紅字括號 (220)
        if amt > 0:
            excel_amt_str = f"{amt:,}"
            amt_cls = "sb-amt-pos"
            settle_html = (
                f'<div class="sb-settle-wrap">'
                f'<span class="sb-badge-pos">🏆 {sb["player1_name"]} +{diff_pts}分 (+${amt:,})</span>'
                f'<span class="sb-badge-neg">{sb["player2_name"]} -{diff_pts}分 (-${amt:,})</span>'
                f'</div>'
            )
        elif amt < 0:
            excel_amt_str = f"({abs(amt):,})"
            amt_cls = "sb-amt-neg"
            settle_html = (
                f'<div class="sb-settle-wrap">'
                f'<span class="sb-badge-pos">🏆 {sb["player2_name"]} +{abs(diff_pts)}分 (+${abs(amt):,})</span>'
                f'<span class="sb-badge-neg">{sb["player1_name"]} -{abs(diff_pts)}分 (-${abs(amt):,})</span>'
                f'</div>'
            )
        else:
            excel_amt_str = "0"
            amt_cls = "muted-txt"
            settle_html = '<span class="muted-txt" style="font-size:0.74rem;white-space:nowrap">🤝 目前平手 (0分 / $0)</span>'

        p1_c = owner_colors.get(sb["player1_code"], "#2563eb")
        p2_c = owner_colors.get(sb["player2_code"], "#64748b")
        sb_search_key = f"#{sb['id']} {sb['team1_en']} {sb['team1_zh']} {sb['team2_en']} {sb['team2_zh']} {sb['player1_name']} {sb['player2_name']}".lower()

        sb_table_rows_html.append(
            f"""
            <tr class="sb-row" data-p1="{sb['player1_name']}" data-p2="{sb['player2_name']}" data-search="{sb_search_key}">
                <td class="sb-id">{sb['id']}</td>
                <td>
                    <div class="sb-team-cell">
                        <img src="{logo_url(sb['team1_en'])}" alt="{sb['team1_zh']}">
                        <div>
                            <div class="sb-t-en">{sb['team1_en']} <small>({sb['team1_zh']})</small></div>
                            <div class="sb-t-pts {t1_cls}">目前勝負分：<b>{t1_psign}{sb['team1_pts']}</b> 分</div>
                        </div>
                    </div>
                </td>
                <td>
                    <div class="sb-team-cell">
                        <img src="{logo_url(sb['team2_en'])}" alt="{sb['team2_zh']}">
                        <div>
                            <div class="sb-t-en">{sb['team2_en']} <small>({sb['team2_zh']})</small></div>
                            <div class="sb-t-pts {t2_cls}">目前勝負分：<b>{t2_psign}{sb['team2_pts']}</b> 分</div>
                        </div>
                    </div>
                </td>
                <td style="text-align:center;font-weight:700;white-space:nowrap;font-size:0.82rem" class="{amt_cls}">
                    {diff_sign}{diff_pts} 分
                </td>
                <td class="sb-amt-cell {amt_cls}">{excel_amt_str}</td>
                <td style="white-space:nowrap">
                    <span class="m-owner" style="background:{p1_c}15;color:{p1_c};font-size:0.75rem;padding:2px 8px;display:inline-block;white-space:nowrap">
                        {sb['player1_code']} · {sb['player1_name']}
                    </span>
                </td>
                <td style="white-space:nowrap">
                    <span class="m-owner" style="background:{p2_c}15;color:{p2_c};font-size:0.75rem;padding:2px 8px;display:inline-block;white-space:nowrap">
                        {sb['player2_code']} · {sb['player2_name']}
                    </span>
                </td>
                <td>{settle_html}</td>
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
            f'<button class="tab-btn match-tab-btn{active_cls}" onclick="filterGames(\'{d}\', this)">{latest_tag}{d} ({cnt}場)</button>'
        )
    date_btns_html.append(
        f'<button class="tab-btn match-tab-btn" onclick="filterGames(\'ALL\', this)">全部歷史日期 ({total_games_count}場)</button>'
    )

    game_cards_html = []
    bet_per_point = int(config.get("bet_per_point", 10))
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

    # 5x5 對戰損益矩陣 (同時顯示：合併總損益、季賽損益、外插損益)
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
                reg_val = h2h_money[c1][c2]
                sb_val = h2h_sb_money[c1][c2]
                tot_val = reg_val + sb_val
                w_cnt, l_cnt = h2h_wl[c1][c2]
                cls = "mx-pos" if tot_val > 0 else ("mx-neg" if tot_val < 0 else "mx-zero")
                tsign = "+" if tot_val > 0 else ""
                rsign = "+" if reg_val > 0 else ""
                ssign = "+" if sb_val > 0 else ""
                tds.append(
                    f'<td class="{cls}">'
                    f'<div class="mx-v">{tsign}${tot_val:,}</div>'
                    f'<div class="mx-s">季賽 {rsign}${reg_val:,} ({w_cnt}勝{l_cnt}敗)</div>'
                    f'<div class="mx-s">外插 {ssign}${sb_val:,}</div>'
                    f"</td>"
                )
        c1_color = owner_colors.get(c1, "#2563eb")
        matrix_trs.append(
            f'<tr><td class="mx-head"><span class="p-avatar xs" style="background:{c1_color}">{c1}</span> <b>{player_names[c1]}</b></td>{"".join(tds)}</tr>'
        )

    # 5 人旗下 30 支球隊卡片 (同時顯示季賽、外插與合併總損益)
    roster_cards_html = []
    for p in standings:
        code = p["code"]
        c = owner_colors.get(code, "#2563eb")
        tot_msign = "+" if p["total_money"] >= 0 else ""
        reg_msign = "+" if p["net_money"] >= 0 else ""
        sb_msign = "+" if p["sb_money"] >= 0 else ""
        t_rows = []
        for t in teams_by_owner.get(code, []):
            tsign = "+" if t["net_money"] >= 0 else ""
            tpsign = "+" if t["net_points"] >= 0 else ""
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
                        <div class="r-wl">{t['wins']}勝 {t['losses']}敗 · <span class="{tcls}">{tpsign}{t['net_points']}分</span></div>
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
                            <div class="p-sub">季賽 {reg_msign}${p['net_money']:,} ｜ 外插 {sb_msign}${p['sb_money']:,}</div>
                        </div>
                    </div>
                    <div style="text-align:right">
                        <div style="font-size:0.72rem;color:#64748b;font-weight:700">合併總損益</div>
                        <div class="r-total {'pos-txt' if p['total_money']>=0 else 'neg-txt'}">{tot_msign}NT$ {p['total_money']:,}</div>
                    </div>
                </div>
                <div class="r-list">{"".join(t_rows)}</div>
            </div>
            """
        )

    # 準備傳給 Chart.js 的 JSON 資料
    chart_dates_json = json.dumps([d[5:] for d in all_dates_asc], ensure_ascii=False)
    chart_datasets = []
    for p in standings:
        c = owner_colors.get(p["code"], "#2563eb")
        chart_datasets.append(
            {
                "code": p["code"],
                "label": f"{p['name']} ({p['code']})",
                "data": daily_cum_total_money[p["code"]],
                "regData": daily_cum_money[p["code"]],
                "borderColor": c,
                "backgroundColor": c + "20",
            }
        )
    chart_datasets_json = json.dumps(chart_datasets, ensure_ascii=False)

    bar_labels_json = json.dumps([p["name"] for p in standings], ensure_ascii=False)
    bar_reg_values_json = json.dumps([p["net_money"] for p in standings])
    bar_sb_values_json = json.dumps([p["sb_money"] for p in standings])
    bar_tot_values_json = json.dumps([p["total_money"] for p in standings])

    bar_breakdown_items_html = []
    for p in standings:
        tot_m = p["total_money"]
        reg_m = p["net_money"]
        sb_m = p["sb_money"]
        tot_sign = "+" if tot_m >= 0 else ""
        reg_sign = "+" if reg_m >= 0 else ""
        sb_sign = "+" if sb_m >= 0 else ""
        tot_cls = "pos-txt" if tot_m > 0 else ("neg-txt" if tot_m < 0 else "muted-txt")
        bar_breakdown_items_html.append(
            f"""
            <div class="np-item">
                <div class="np-name">{p['name']}</div>
                <div class="np-total {tot_cls}">{tot_sign}${tot_m:,}</div>
                <div class="np-sub">季賽 {reg_sign}${reg_m:,}</div>
                <div class="np-sub">外插 {sb_sign}${sb_m:,}</div>
            </div>
            """
        )

    donut_labels_json = json.dumps([p["name"] for p in standings], ensure_ascii=False)
    donut_values_json = json.dumps([p["wins"] for p in standings])
    donut_colors_json = json.dumps([owner_colors.get(p["code"], "#2563eb") for p in standings])

    now_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    top_tot_sign = "+" if top_total_player["total_money"] >= 0 else ""
    top_reg_sign = "+" if top_reg_player["net_money"] >= 0 else ""
    top_sb_sign = "+" if top_sb_player["sb_money"] >= 0 else ""
    public_url = config.get("public_web_url", "https://christw228-afk.github.io/NBA2026/Saiman/")

    player_select_options = [
        '<option value="ALL_TOTAL">全部玩家 · 合併總損益走勢 (季賽+外插)</option>',
        '<option value="ALL_REG">全部玩家 · 僅季賽損益走勢</option>',
    ]
    for p in standings:
        player_select_options.append(f'<option value="{p["code"]}">{p["name"]} ({p["code"]}) 單獨走勢</option>')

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
            grid-template-columns: repeat(5, 1fr);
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
            padding: 10px 12px;
            background: #f8fafc;
            color: var(--text-sub);
            font-size: 0.78rem;
            font-weight: 700;
            border-bottom: 1px solid var(--border);
            white-space: nowrap;
            vertical-align: middle;
            line-height: 1.35;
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
        .score-cell {{ white-space: nowrap; }}
        .sc-pts {{ font-size: 0.92rem; font-weight: 800; }}
        .sc-money {{ font-size: 0.85rem; font-weight: 700; margin-top: 2px; }}
        .sc-sub {{ font-size: 0.72rem; color: var(--text-sub); margin-top: 2px; }}
        .sb-col {{ background: #faf5ff; border-left: 1px dashed #e9d5ff; border-right: 1px dashed #e9d5ff; }}
        .total-col {{ background: #eff6ff; border-left: 2px solid #bfdbfe; border-right: 2px solid #bfdbfe; }}
        .sc-pts-lg {{ font-size: 1.08rem; font-weight: 900; }}
        .sc-money-lg {{ font-size: 1.02rem; font-weight: 800; margin-top: 2px; }}
        .sc-formula {{ font-size: 0.7rem; color: var(--text-sub); margin-top: 3px; font-weight: 600; }}
        .sb-pgrid {{
            display: grid;
            grid-template-columns: repeat(5, minmax(0, 1fr));
            gap: 10px;
            margin-bottom: 16px;
        }}
        .sb-pcard {{
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 11px 13px;
            background: #f8fafc;
            display: flex;
            flex-direction: column;
            gap: 8px;
            transition: all 0.15s;
            overflow: hidden;
        }}
        .sb-pcard:hover {{
            border-color: var(--primary);
            background: #fff;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.08);
        }}
        .sb-pcard-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 6px;
            width: 100%;
        }}
        .sb-pcard-right {{
            text-align: right;
            white-space: nowrap;
            flex-shrink: 0;
        }}
        .sb-pcard-sub {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 0.72rem;
            color: var(--text-sub);
            border-top: 1px dashed #e2e8f0;
            padding-top: 6px;
            width: 100%;
            white-space: nowrap;
        }}
        #sideBetsTable td {{
            padding: 9px 10px;
        }}
        .sb-settle-wrap {{
            display: flex;
            flex-wrap: wrap;
            gap: 4px;
            align-items: center;
        }}
        .sb-badge-pos {{
            background: var(--pos-soft);
            color: var(--pos);
            font-weight: 700;
            font-size: 0.72rem;
            padding: 2px 6px;
            border-radius: 5px;
            white-space: nowrap;
            display: inline-block;
            line-height: 1.3;
        }}
        .sb-badge-neg {{
            background: var(--neg-soft);
            color: var(--neg);
            font-weight: 700;
            font-size: 0.72rem;
            padding: 2px 6px;
            border-radius: 5px;
            white-space: nowrap;
            display: inline-block;
            line-height: 1.3;
        }}
        .sb-team-cell {{
            display: flex;
            align-items: center;
            gap: 8px;
            white-space: nowrap;
        }}
        .sb-team-cell img {{ width: 24px; height: 24px; object-fit: contain; }}
        .sb-t-en {{ font-weight: 800; font-size: 0.82rem; color: var(--text-main); }}
        .sb-t-en small {{ font-weight: 500; color: var(--text-sub); font-size: 0.72rem; }}
        .sb-t-pts {{ font-size: 0.71rem; }}
        .sb-id {{
            background: #fef9c3;
            font-weight: 800;
            text-align: center;
            width: 40px;
            color: #854d0e;
            font-size: 0.82rem;
        }}
        .sb-amt-cell {{
            font-size: 0.92rem;
            font-weight: 900;
            text-align: center;
            white-space: nowrap;
        }}
        .sb-amt-pos {{ color: #0f172a; }}
        .sb-amt-neg {{ color: #dc2626; }}
        .pills-wrap {{ display: flex; flex-wrap: wrap; gap: 5px; }}
        .team-pill {{
            display: inline-flex;
            align-items: center;
            gap: 4px;
            background: #f8fafc;
            border: 1px solid var(--border);
            border-radius: 6px;
            padding: 3px 6px;
            font-size: 0.74rem;
            white-space: nowrap;
        }}
        .team-pill img {{ width: 16px; height: 16px; object-fit: contain; }}
        .standings-pills {{
            gap: 3px;
            max-width: 270px;
        }}
        .standings-pills .team-pill {{
            padding: 2px 5px;
            font-size: 0.67rem;
            gap: 3px;
            border-radius: 5px;
            line-height: 1.25;
        }}
        .standings-pills .team-pill img {{
            width: 13px;
            height: 13px;
        }}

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
            font-size: 0.74rem;
            padding: 2px 7px;
            border-radius: 6px;
            white-space: nowrap;
        }}
        .badge-neg {{
            background: var(--neg-soft);
            color: var(--neg);
            font-weight: 700;
            font-size: 0.74rem;
            padding: 2px 7px;
            border-radius: 6px;
            white-space: nowrap;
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
            .sb-pgrid {{ grid-template-columns: repeat(auto-fill, minmax(195px, 1fr)); }}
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
    </style>
</head>
<body>
    <div class="app-window">
        <aside class="sidebar">
            <div class="brand">
                <div class="brand-icon">🏀</div>
                <span>NBA 2026-27</span>
            </div>
            <nav class="nav-list">
                <a class="nav-item active" onclick="scrollToSec('sec-analytics', this)">📊 數據總覽 Analytics</a>
                <a class="nav-item" onclick="scrollToSec('sec-standings', this)">🏆 總分排行榜 Standings</a>
                <a class="nav-item" onclick="scrollToSec('sec-sidebets', this)">🎲 外插對戰表 Side Bets</a>
                <a class="nav-item" onclick="scrollToSec('sec-matchups', this)">🔥 每日對戰 Matchups</a>
                <a class="nav-item" onclick="scrollToSec('sec-matrix', this)">🤝 對戰損益矩陣 Matrix</a>
                <a class="nav-item" onclick="scrollToSec('sec-teams', this)">📋 30支球隊分隊 Teams</a>
            </nav>
            <div class="promo-box">
                <div class="promo-title">💵 賽季 & 外插計價規則</div>
                <div class="promo-sub">每 1 分差 = NT$ {bet_per_point} 元<br>內戰計 1勝1敗、金額 0 元<br>外插 = 兩隊目前勝負分差 × {bet_per_point} 元</div>
                <a class="promo-btn" href="{public_url}" target="_blank">🌐 線上公開固定網址</a>
            </div>
            <div class="user-profile">
                <div class="user-avatar">NBA</div>
                <div class="user-meta">
                    <div class="u-name">5 人分隊聯盟</div>
                    <div class="u-role">一人 6 隊 · 含 124 筆外插</div>
                </div>
            </div>
        </aside>

        <div class="main-area">
            <header class="topbar">
                <div class="topbar-title">
                    <h1>Analytics · NBA 2026-27 季賽 & 外插合併獎金儀表板</h1>
                    <p>統計期間：2026-10-21（開季）至 {tw_date_str} ｜ 最後更新：{now_str}（台灣時間）</p>
                </div>
                <div class="topbar-actions">
                    <div class="search-box">
                        <input type="text" id="searchInput" placeholder="搜尋球隊、玩家或外插..." oninput="searchMatches(this.value)">
                    </div>
                    <div class="date-pill">📅 截止日：{tw_date_str}</div>
                </div>
            </header>

            <main class="content" id="sec-analytics">
                <!-- 第一排：4 張 KPI 卡片 -->
                <div class="kpi-row">
                    <div class="kpi-card">
                        <div class="kpi-icon blue">👑</div>
                        <div class="kpi-body">
                            <div class="kpi-label">合併總賞金領先王 (季賽+外插)</div>
                            <div class="kpi-val">{top_total_player['name']} ({top_tot_sign}${top_total_player['total_money']:,})</div>
                            <div class="kpi-trend">↑ 合併 {top_tot_sign}{top_total_player['total_points']}分（季賽 {top_total_player['net_points']:+d}分 + 外插 {top_total_player['sb_points']:+d}分）</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon green">🏀</div>
                        <div class="kpi-body">
                            <div class="kpi-label">目前季賽領先王 (Regular Leader)</div>
                            <div class="kpi-val">{top_reg_player['name']} ({top_reg_sign}${top_reg_player['net_money']:,})</div>
                            <div class="kpi-trend">↑ 季賽總分 {top_reg_sign}{top_reg_player['net_points']}分（{top_reg_player['wins']}勝 {top_reg_player['losses']}敗）</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon purple">🎲</div>
                        <div class="kpi-body">
                            <div class="kpi-label">目前外插領先王 (Side Bets Leader)</div>
                            <div class="kpi-val">{top_sb_player['name']} ({top_sb_sign}${top_sb_player['sb_money']:,})</div>
                            <div class="kpi-trend">↑ 外插總分 {top_sb_sign}{top_sb_player['sb_points']}分（{top_sb_player['sb_wins']}贏 {top_sb_player['sb_losses']}輸 {top_sb_player['sb_ties']}平）</div>
                        </div>
                        <div class="kpi-dots">⋮</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-icon amber">⚡</div>
                        <div class="kpi-body">
                            <div class="kpi-label">單場最高賞金 (累計 {total_games_count} 場完賽)</div>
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
                                <div class="card-subtitle">可切換檢視「合併總損益走勢 (季賽+外插)」、「僅季賽走勢」或單一玩家</div>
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
                                <div class="card-subtitle">5 位玩家旗下球隊總勝場數分佈</div>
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
                                <div class="card-subtitle">季賽 + 外插 總和（下方小字顯示季賽與外插個別金額）</div>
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
                                <div class="card-subtitle">依旗下 6 支球隊綜合勝率排序</div>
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
                                <div class="card-subtitle">為主人賺進最多勝負分與獎金的前 6 名球隊</div>
                            </div>
                        </div>
                        <table class="tp-table">
                            <thead>
                                <tr>
                                    <th>球隊 (目前勝負分)</th>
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

                <!-- 第四排：5 人完整排行榜（分開顯示：季賽總分、外插總分、合併總分） -->
                <div class="card" id="sec-standings">
                    <div class="card-head" style="flex-wrap:wrap">
                        <div>
                            <div class="card-title">🏆 賽季累計戰績 & 損益完整排行榜（季賽 ／ 外插 ／ 合併總分）</div>
                            <div class="card-subtitle">清楚分開呈現每位玩家的「目前季賽總分」、「外插總分」以及兩者相加的「合併總分與總金額」</div>
                        </div>
                        <div class="tabs-bar" style="margin-bottom:0">
                            <button class="tab-btn sort-btn active" onclick="sortStandings('total', this)">🔥 依合併總分排序</button>
                            <button class="tab-btn sort-btn" onclick="sortStandings('reg', this)">🏀 依季賽總分排序</button>
                            <button class="tab-btn sort-btn" onclick="sortStandings('sb', this)">🎲 依外插總分排序</button>
                        </div>
                    </div>
                    <div class="table-scroll">
                        <table class="full-table" id="standingsTable">
                            <thead>
                                <tr>
                                    <th>名次</th>
                                    <th>玩家</th>
                                    <th>季賽戰績<br>(勝率)</th>
                                    <th>🏀 季賽總分<br>金額</th>
                                    <th class="sb-col">🎲 外插分數<br>金額</th>
                                    <th class="total-col">👑 合併總分<br>總金額 (季賽+外插)</th>
                                    <th>旗下 6 隊表現<br><span style="font-size:0.67rem;font-weight:normal">勝-敗 / 勝負分 / 獎金</span></th>
                                </tr>
                            </thead>
                            <tbody id="standingsTbody">
                                {"".join(standings_table_html)}
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- 第五排：外插對戰表 (124 筆完整明細) -->
                <div class="card" id="sec-sidebets">
                    <div class="card-head" style="flex-wrap:wrap">
                        <div>
                            <div class="card-title">🎲 外插對戰表（共 {len(sb_rows)} 筆完整明細）</div>
                            <div class="card-subtitle">
                                計算規則：比對左隊與右隊目前的「勝負分」，分差 × {bet_per_point} 元即為外插勝負金額（紅字括號代表左方玩家落後、右方玩家贏得該金額）
                            </div>
                        </div>
                    </div>

                    <!-- 30 支球隊目前勝負分速查 -->
                    <div style="background:#f8fafc;border:1px solid var(--border);border-radius:12px;padding:12px 14px;margin-bottom:16px">
                        <div style="font-size:0.8rem;font-weight:800;color:var(--text-sub);margin-bottom:8px">
                            📌 30 支球隊目前「勝負分」即時速查（依勝負分由高至低排列，供核對下方外插表）：
                        </div>
                        <div class="pills-wrap">
                            {"".join(team_pts_chips_html)}
                        </div>
                    </div>

                    <!-- 5 位玩家外插單項匯總卡 -->
                    <div class="sb-pgrid">
                        {"".join(sb_player_cards_html)}
                    </div>

                    <!-- 外插篩選按鈕 -->
                    <div class="tabs-bar">
                        {"".join(sb_filter_btns_html)}
                    </div>

                    <div class="table-scroll" style="max-height:680px;overflow-y:auto;border:1px solid var(--border);border-radius:12px">
                        <table class="full-table" id="sideBetsTable">
                            <thead style="position:sticky;top:0;z-index:5;box-shadow:0 1px 2px rgba(0,0,0,0.06)">
                                <tr>
                                    <th style="background:#dc2626;color:#fff;text-align:center;width:40px">#</th>
                                    <th style="background:#dc2626;color:#fff">左方球隊<br><small style="font-weight:normal;opacity:0.9">(目前勝負分)</small></th>
                                    <th style="background:#dc2626;color:#fff">右方球隊<br><small style="font-weight:normal;opacity:0.9">(目前勝負分)</small></th>
                                    <th style="background:#dc2626;color:#fff;text-align:center">勝負<br>分差</th>
                                    <th style="background:#dc2626;color:#fff;text-align:center">勝負<br>金額</th>
                                    <th style="background:#dc2626;color:#fff">左方下注者<br><small style="font-weight:normal;opacity:0.9">(挺左隊)</small></th>
                                    <th style="background:#dc2626;color:#fff">右方下注者<br><small style="font-weight:normal;opacity:0.9">(挺右隊)</small></th>
                                    <th style="background:#dc2626;color:#fff">目前外插<br>結算</th>
                                </tr>
                            </thead>
                            <tbody>
                                {"".join(sb_table_rows_html)}
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- 第六排：每日對戰比分明細 -->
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

                <!-- 第七排：5x5 對戰損益矩陣 -->
                <div class="card" id="sec-matrix">
                    <div class="card-head">
                        <div>
                            <div class="card-title">🤝 玩家 5x5 對戰損益矩陣（合併總計 & 季賽/外插明細）</div>
                            <div class="card-subtitle">左列玩家 對戰 上方玩家 的累計合併淨損益（內含季賽對戰與外插對戰拆解）</div>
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

                <!-- 第八排：5 人分隊 & 30 支球隊卡片 -->
                <div class="card" id="sec-teams">
                    <div class="card-head">
                        <div>
                            <div class="card-title">📋 5 人分隊 & 30 支球隊完整卡片</div>
                            <div class="card-subtitle">一人 6 支球隊之東西區分佈、戰績、目前勝負分與獎金貢獻</div>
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
        const barRegValues = {bar_reg_values_json};
        const barSbValues = {bar_sb_values_json};
        const barTotValues = {bar_tot_values_json};
        const donutLabels = {donut_labels_json};
        const donutValues = {donut_values_json};
        const donutColors = {donut_colors_json};

        const lineCtx = document.getElementById('trendLineChart').getContext('2d');
        let lineChart = new Chart(lineCtx, {{
            type: 'line',
            data: {{
                labels: chartDates,
                datasets: allDatasets.map(d => ({{
                    label: d.label + ' 合併總計',
                    data: d.data,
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
                            label: ctx => `${{ctx.dataset.label}}: ${{ctx.parsed.y >= 0 ? '+' : ''}}NT$ ${{ctx.parsed.y}}`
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
            if (code === 'ALL_TOTAL') {{
                lineChart.data.datasets = allDatasets.map(d => ({{
                    label: d.label + ' 合併總計',
                    data: d.data,
                    borderColor: d.borderColor,
                    backgroundColor: d.backgroundColor,
                    borderWidth: 2.5,
                    pointRadius: 4,
                    tension: 0.3,
                    fill: false
                }}));
            }} else if (code === 'ALL_REG') {{
                lineChart.data.datasets = allDatasets.map(d => ({{
                    label: d.label + ' 季賽損益',
                    data: d.regData,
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
                    lineChart.data.datasets = [
                        {{
                            label: target.label + ' 合併總計 (季賽+外插)',
                            data: target.data,
                            borderColor: target.borderColor,
                            backgroundColor: grad,
                            borderWidth: 3,
                            pointRadius: 5,
                            pointBackgroundColor: '#fff',
                            pointBorderWidth: 2.5,
                            tension: 0.3,
                            fill: true
                        }},
                        {{
                            label: target.label + ' 僅季賽損益',
                            data: target.regData,
                            borderColor: '#64748b',
                            borderDash: [5, 5],
                            borderWidth: 2,
                            pointRadius: 3,
                            tension: 0.3,
                            fill: false
                        }}
                    ];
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
                    label: '季賽 + 外插 總和 (NT$)',
                    data: barTotValues,
                    backgroundColor: barTotValues.map(v => v >= 0 ? '#2563eb' : '#f43f5e'),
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
                                const sb = barSbValues[idx];
                                const tSign = tot >= 0 ? '+' : '';
                                const rSign = reg >= 0 ? '+' : '';
                                const sSign = sb >= 0 ? '+' : '';
                                return [
                                    `合併總和: ${{tSign}}NT$ ${{tot}}`,
                                    `季賽: ${{rSign}}NT$ ${{reg}} ｜ 外插: ${{sSign}}NT$ ${{sb}}`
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
                    x: {{ grid: {{ display: false }} }}
                }}
            }}
        }});

        function sortStandings(mode, btn) {{
            document.querySelectorAll('.sort-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const tbody = document.getElementById('standingsTbody');
            const rows = Array.from(tbody.querySelectorAll('tr'));
            const attr = mode === 'reg' ? 'data-reg' : (mode === 'sb' ? 'data-sb' : 'data-total');
            rows.sort((a, b) => parseInt(b.getAttribute(attr), 10) - parseInt(a.getAttribute(attr), 10));
            rows.forEach((r, i) => {{
                const rkCell = r.querySelector('.rk-col');
                rkCell.textContent = i === 0 ? '🥇' : (i === 1 ? '🥈' : (i === 2 ? '🥉' : `#${{i + 1}}`));
                tbody.appendChild(r);
            }});
        }}

        let currentSbPlayer = 'ALL';
        function filterSideBets(player, btn) {{
            currentSbPlayer = player;
            document.querySelectorAll('.sb-tab-btn').forEach(b => {{
                if (btn) {{
                    b.classList.toggle('active', b === btn);
                }} else {{
                    b.classList.toggle('active', b.textContent.startsWith(player === 'ALL' ? '全部' : player));
                }}
            }});
            applySideBetFilters();
        }}

        function applySideBetFilters() {{
            const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();
            document.querySelectorAll('.sb-row').forEach(row => {{
                const p1 = row.getAttribute('data-p1');
                const p2 = row.getAttribute('data-p2');
                const pMatch = (currentSbPlayer === 'ALL' || p1 === currentSbPlayer || p2 === currentSbPlayer);
                const sMatch = (!q || row.getAttribute('data-search').includes(q));
                row.style.display = (pMatch && sMatch) ? '' : 'none';
            }});
        }}

        let currentDateFilter = '{default_date_filter}';
        function filterGames(dateStr, btn) {{
            currentDateFilter = dateStr;
            document.querySelectorAll('.match-tab-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            applyMatchFilters();
        }}

        function searchMatches(q) {{
            applyMatchFilters();
            applySideBetFilters();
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

        standings = get_standings(conn, up_to_tw_date=tw_date_str, config=config)
        team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str, config=config)
        teams_by_owner: Dict[str, List[dict]] = {}
        for t in team_rows:
            teams_by_owner.setdefault(t["owner_code"], []).append(t)

        bet_per_point = int(config.get("bet_per_point", 10))
        us_date_str = tw_date_to_us_date(tw_date_str)

        nodes = [
            {
                "tag": "p",
                "children": [
                    f"📅 統計日期：台灣時間 {tw_date_str}（對應美東賽程 {us_date_str}）｜ 計價：每 1 分差 = NT$ {bet_per_point}"
                ],
            },
            {"tag": "hr", "children": []},
            {"tag": "h3", "children": ["📊 賽季累計戰績 & 損益排行榜（季賽 + 外插合併）"]},
        ]

        for rank, p in enumerate(standings, 1):
            medal = "🥇" if rank == 1 else "🥈" if rank == 2 else "🥉" if rank == 3 else f"#{rank}"
            tot_sign = "+" if p["total_money"] >= 0 else ""
            tot_psign = "+" if p["total_points"] >= 0 else ""
            reg_sign = "+" if p["net_money"] >= 0 else ""
            reg_psign = "+" if p["net_points"] >= 0 else ""
            sb_sign = "+" if p["sb_money"] >= 0 else ""
            sb_psign = "+" if p["sb_points"] >= 0 else ""
            nodes.append(
                {
                    "tag": "h4",
                    "children": [
                        f"{medal} {p['name']} ({p['code']}) ｜ 合併總計 {tot_psign}{p['total_points']}分 ({tot_sign}NT$ {p['total_money']:,})"
                    ],
                }
            )
            t_list = teams_by_owner.get(p["code"], [])
            t_str = "、".join(
                f"{t['name_zh']}({t['wins']}勝{t['losses']}敗, {'+' if t['net_points']>=0 else ''}{t['net_points']}分/{'+' if t['net_money']>=0 else ''}${t['net_money']})"
                for t in t_list
            )
            nodes.append(
                {
                    "tag": "p",
                    "children": [
                        f"• 季賽：{p['wins']}勝 {p['losses']}敗（{p['win_pct']:.1f}%）｜ 季賽總分：{reg_psign}{p['net_points']} 分（{reg_sign}NT$ {p['net_money']:,}）\n"
                        f"• 外插：{p['sb_wins']}贏 {p['sb_losses']}輸 {p['sb_ties']}平（共 {p['sb_count']} 筆）｜ 外插總分：{sb_psign}{p['sb_points']} 分（{sb_sign}NT$ {p['sb_money']:,}）\n"
                        f"• 旗下球隊：{t_str}"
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
    bet_per_point = int(config.get("bet_per_point", 10))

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
    lines.append("👑 【賽季 + 外插 合併總排行榜】")
    standings = get_standings(conn, up_to_tw_date=tw_date_str, config=config)
    for rank, p in enumerate(standings, 1):
        tot_sign = "+" if p["total_money"] >= 0 else ""
        tot_psign = "+" if p["total_points"] >= 0 else ""
        reg_sign = "+" if p["net_money"] >= 0 else ""
        reg_psign = "+" if p["net_points"] >= 0 else ""
        sb_sign = "+" if p["sb_money"] >= 0 else ""
        sb_psign = "+" if p["sb_points"] >= 0 else ""
        lines.append(
            f"{rank}. {p['name']:<6} ({p['code']})：合併 {tot_psign}{p['total_points']}分 ({tot_sign}{p['total_money']}元)\n"
            f"   ├─ 🏀 季賽：{p['wins']}勝{p['losses']}敗 ({p['win_pct']:.1f}%) ｜ {reg_psign}{p['net_points']}分 ({reg_sign}{p['net_money']}元)\n"
            f"   └─ 🎲 外插：{p['sb_wins']}贏{p['sb_losses']}輸{p['sb_ties']}平 (共{p['sb_count']}筆) ｜ {sb_psign}{p['sb_points']}分 ({sb_sign}{p['sb_money']}元)"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("📋 【各玩家旗下球隊戰績 & 勝負分】")
    team_rows = get_team_standings(conn, up_to_tw_date=tw_date_str, config=config)
    teams_by_owner: Dict[str, List[dict]] = {}
    for t in team_rows:
        teams_by_owner.setdefault(t["owner_code"], []).append(t)

    for p in standings:
        code = p["code"]
        t_list = teams_by_owner.get(code, [])
        t_parts = [
            f"{t['name_zh']}({t['wins']}-{t['losses']}, {'+' if t['net_points']>=0 else ''}{t['net_points']}分)"
            for t in t_list
        ]
        lines.append(f"• {p['name']}：{'、'.join(t_parts)}")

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
    支援透過 github_subdir 指定子目錄（例如 Saiman/index.html），不會覆蓋根目錄報表！
    """
    gh_token = os.environ.get("GITHUB_TOKEN") or config.get("github_token", "")
    gh_owner = config.get("github_owner", "")
    gh_repo = config.get("github_repo", "NBA2026")
    gh_subdir = (config.get("github_subdir") or "").strip("/")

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
            remote_path = f"{gh_subdir}/{target_file}" if gh_subdir else target_file
            api_url = f"https://api.github.com/repos/{gh_owner}/{gh_repo}/contents/{remote_path}"
            get_resp = requests.get(api_url, headers=headers, timeout=15)
            payload = {
                "message": f"Auto update NBA 2026-27 report [{remote_path}] ({datetime.datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')})",
                "content": b64_content,
            }
            if get_resp.status_code == 200:
                payload["sha"] = get_resp.json().get("sha")

            put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
            if put_resp.status_code not in (200, 201):
                print(f"⚠️ GitHub Pages 更新 {remote_path} 失敗 ({put_resp.status_code}): {put_resp.text}")
                return config.get("public_web_url", "").strip() or None

        if gh_subdir:
            pages_url = f"https://{gh_owner}.github.io/{gh_repo}/{gh_subdir}/"
        else:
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

        dashboard_url = None
        if no_github:
            dashboard_url = config.get("public_web_url", "").strip() or None
            print("⏭️ 已略過程式內建 GitHub 上傳（改由外部排程上傳）。")
        elif config.get("enable_github_upload", False):
            dashboard_url = publish_to_github_pages(html_path, config)
            if dashboard_url:
                print(f"🚀 已自動同步上傳至 GitHub Pages 公開網址：{dashboard_url}")
        else:
            print("ℹ️ 目前設定為僅更新本地端 report.html（暫不上傳至 GitHub Pages）。")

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
